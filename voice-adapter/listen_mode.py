"""Listening / brainstorming mode for a live call: the voice sits in the room, keeps notes, and speaks only when spoken to.

Pure standard library: the call controller (mobile_live.Call) owns the wire; this module owns the decisions.

Modes (the hermes-meetings data-channel protocol, see `normalize_mode`):
  active     the default: every behaviour of the call is unchanged.
  listening  silent-first brainstorming: unaddressed speech is buffered and mined for notes, never answered.
  paired     the same gating while a meeting bridge (hermes-meetings) is paired with the call and feeds guest context.

Data channel (phone/bot <-> adapter):
  in   {"type": "session.mode.set", "mode": "active"|"listening"|"paired", "epoch"?: <int>}  (owner/bot channel only)
  out  {"type": "session.mode.state", "mode": ..., "epoch": <int>, "ts": <unix s>}           (after every set or switch)
  out  {"type": "session.mode.note", "kind": "idea"|"decision"|"ask"|"summary", "text": ..., "speaker": ..., "ts": ...}

Authority: only the owner's own speech can switch modes or produce an `ask`. Guest context (session.thinking.append
from a meeting bridge) is context only: it is buffered and can yield ideas/decisions, nothing else.

Latency budget: nothing here is sent to the voice provider before the caller's first turn, and the rolling transcript
context is bounded by MAX_CONTEXT_BYTES, below latency_gate.BUDGET["pre_turn_context_bytes"] (1,000 B). The only
provider append this mode makes is one short mode note (MODE_NOTES, < 500 B) per switch.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable
import unicodedata

LOG = logging.getLogger(__name__)

ACTIVE, LISTENING, PAIRED = "active", "listening", "paired"
MODES = (ACTIVE, LISTENING, PAIRED)
QUIET_MODES = frozenset({LISTENING, PAIRED})

LISTEN_STALE_TTL_S = 60.0  # a reply that lands later than this after its request is a note, never speech
BUFFER_WINDOW_S = 30.0  # rolling transcript window
BUFFER_MAX_CHARS = 800  # rolling transcript size bound
MAX_CONTEXT_BYTES = 800  # transcript context handed to a delegation (< latency_gate's 1,000 B pre-turn budget)
MAX_REQUEST_CHARS = 4000  # a delegated request; longer turns keep their lead, explicit asks and tail
MAX_NOTE_CHARS = 280
COMMAND_MAX_WORDS = 8
DISPATCH_MEMORY = 128  # request start times kept for the stale check
DISPATCH_GRACE_S = 2.0  # an addressed turn the voice did not delegate within this long is dispatched by the adapter

# hermes-meetings and older clients name the modes differently; these are the accepted spellings.
MODE_ALIASES = {
    "active": ACTIVE, "owner": ACTIVE, "normal": ACTIVE, "on": ACTIVE,
    "listening": LISTENING, "listen": LISTENING, "brainstorm": LISTENING, "brainstorming": LISTENING,
    "passive": LISTENING,
    "paired": PAIRED, "pair": PAIRED, "meeting": PAIRED,
}

# One silent provider note per switch (commentary channel, never spoken).
MODE_NOTES = {
    LISTENING: ("Mode: listening. Stay silent: do not reply, comment or delegate unless the owner addresses you by "
                "name or asks you a direct question. If you acknowledge this switch, say only \"Listening.\""),
    PAIRED: ("Mode: paired with a meeting. Stay silent: do not reply, comment or delegate unless the owner addresses "
             "you by name or asks you a direct question. If you acknowledge this switch, say only \"Listening.\""),
    ACTIVE: "Mode: active. Reply and delegate normally again. If you acknowledge this switch, say only \"Back to active.\"",
}

NOTE_KINDS = ("idea", "decision", "ask", "summary")


def normalize_mode(value) -> str | None:
    """The protocol mode for a client's value ("owner" -> "active", "brainstorm" -> "listening"), or None."""
    if not isinstance(value, str):
        return None
    return MODE_ALIASES.get(value.strip().casefold())


def is_quiet(mode: str) -> bool:
    return mode in QUIET_MODES


_GUEST_ENVELOPE = re.compile(
    r"^\s*\[Meeting guest\s+(?P<speaker>[^\]—]+?)(?:\s*(?:—|-\s+)[^\]]*)?\]\s*:\s*(?P<body>.+)$", re.S)


def parse_guest_envelope(text: str, speaker: str = "guest") -> tuple[str, str]:
    """Strip hermes-meetings' safety banner prefix for notes/transcripts while keeping the speaker name."""
    match = _GUEST_ENVELOPE.match(text or "")
    if not match:
        return speaker, text
    parsed_speaker = match.group("speaker").strip() or speaker
    return parsed_speaker, match.group("body").strip()


def _assistant_names() -> tuple[str, ...]:
    raw = os.environ.get("Z0LIVE_ASSISTANT_NAMES", "hermes")
    names = tuple(n.strip().casefold() for n in raw.split(",") if n.strip())
    return names or ("hermes",)


def _words(text: str) -> str:
    """Casefolded words only: punctuation and apostrophes dropped, whitespace collapsed."""
    text = (text or "").casefold().replace("’", "'").replace("'", "")
    return " ".join(re.findall(r"[^\W_]+", text))


# ---------------------------------------------------------------------------------------------------------------------
# Owner voice commands

_ENTER = ("listen mode", "listening mode", "brainstorm mode", "brainstorming mode", "just listen", "passive mode",
          "start listening", "listen only", "only listen")
_EXIT = ("active mode", "back to active", "back to active mode", "resume active", "resume active mode",
         "stop listening", "normal mode", "back to normal", "back to normal mode")


def _command_pattern() -> re.Pattern:
    names = "|".join(re.escape(n) for n in _assistant_names())
    phrase = "|".join(re.escape(p) for p in sorted(_ENTER + _EXIT, key=len, reverse=True))
    return re.compile(
        rf"^(?:(?:hey|hi|ok|okay|yo)\s+)?(?:(?:{names})\s+)?"
        r"(?:(?:please|ok|okay|alright|so|now|um|uh)\s+)*"
        r"(?:(?:go|come|switch|change|get|turn|put)\s+(?:yourself\s+)?(?:(?:to|into|in|on)\s+)?|(?:enter|use)\s+)?"
        rf"(?P<phrase>{phrase})"
        r"(?:\s+(?:please|now|thanks|thank you|for now|for a bit|for a while|for a minute|again))*$")


def parse_command(text: str) -> str | None:
    """"listening" or "active" for a short, standalone mode command ("Hermes, listen mode." / "back to active please");
    None for anything else. A sentence that merely mentions a mode ("we should add a listen mode to the app") never
    matches: the whole utterance must be the command, at most COMMAND_MAX_WORDS words."""
    words = _words(text)
    if not words or len(words.split()) > COMMAND_MAX_WORDS:
        return None
    m = _command_pattern().match(words)
    if not m:
        return None
    return LISTENING if m.group("phrase") in _ENTER else ACTIVE


# ---------------------------------------------------------------------------------------------------------------------
# Direct address

@dataclass(frozen=True)
class Address:
    addressed: bool
    tail: str = ""  # the request with the address stripped
    cue: str = ""  # which cue matched (name, name_end, question, imperative)


def _fold(text: str) -> tuple[str, list[int]]:
    """Accents folded away ("Hermès" -> "Hermes"), with the index in `text` of each folded character, so a match on
    the folded text can hand back the speaker's own words."""
    out: list[str] = []
    where: list[int] = []
    for i, ch in enumerate(text):
        for part in unicodedata.normalize("NFKD", ch):
            if not unicodedata.combining(part):
                out.append(part)
                where.append(i)
    where.append(len(text))
    return "".join(out), where


# Words a speaker puts before a call-out without changing who it is for ("so", "um", "okay so", "wait wait.").
_FILLER = (r"(?:so|um+|uh+|uhm|umm|er+m?|hm+|ah+|oh+|and|but|also|alright|all right|ok(?:ay)?|right|well|actually|"
           r"wait|now|yeah|yes|look|listen|sorry|anyway|anyways|then|hey|hi|hello|yo)")
_GREETING = re.compile(r"\b(?:hey|hi|hello|yo|ok|okay)\b[\s,.!?…—–-]*$", re.I)
_HAIL = re.compile(r"\b(?:hey|hi|hello|yo)\b[\s,]*$", re.I)  # "hey Hermes, ..." is said to it, whatever follows
# Only a sentence end opens a new call-out mid-turn: a comma or colon is a list, a quote ("he said, Hermes, ...") or
# an agenda line ("next item: Hermes"), never an address.
_BEFORE_NAME = re.compile(rf"(?:^|(?P<b>[.!?…]))\s*(?P<lead>(?:{_FILLER}\b[\s,.!?…—–-]*)*)$", re.I)
_BEFORE_SCAN = 120  # characters before a name searched for its opening (bounded: a long turn never rescans itself)
_NAME_HITS = 6  # names in one turn examined at most
# A request opening the words after the name: an imperative, a wh-question or a polite lead.
_IMPERATIVES = frozenset("""please tell give show pull find check look read list remind summarize summarise recap make
file add open create write note put set start stop run send draft book grab get search help play turn take track
quick""".split())
_WH = frozenset("what whats how hows why when where who whos which whose".split())
_MODALS = frozenset("can could would will wont do did does are is was were have has should shall".split())
_CONJUNCTIONS = frozenset("or and nor vs versus but than".split())
# What a yes/no question to the assistant asks about: "is the queue empty?", "did we order filament?".
_ASKED_ABOUT = frozenset("the a an my our we i there anything everything everyone anyone anybody someone".split())
# Talk about the assistant: "Hermes is slow", "Hermes keeps saying", "hey, Hermes just crashed".
_ABOUT = frozenset("""is isnt was wasnt has hasnt had keeps kept said says seems seemed does doesnt did didnt would
will can could should might must just always never still really apparently told tells thinks thought sounds sounded
looks looked went goes got gets crashed broke works worked runs ran wants needs already actually""".split())


def _opening(tail: str) -> tuple[str, list[str]]:
    first = re.match(r"[^.?!]*[.?!]?", tail).group(0).strip()
    return first, _words(first).split()


_ARTICLES = frozenset("the a an".split())


def _first_word(tail: str) -> str:
    words = _words(tail).split()
    return words[0] if words else ""


def _asks_you(tail: str) -> bool:
    """"can you ...", "could you ...", "are you there?": the words after the name put a question or request to it."""
    first, words = _opening(tail)
    return len(words) > 1 and words[0] in _MODALS and words[1] == "you"


def _request_like(tail: str) -> bool:
    """The words after the name are a request or question to it: an imperative ("check ..."), a wh-question
    ("what's ...", not "what, exactly?"), "can you ..." or a yes/no question about the work ("is the queue empty?").
    Never a list ("or Codex?"), a description ("the agent thing") or surprise ("already filed it?")."""
    first, words = _opening(tail)
    if not words or words[0] in _CONJUNCTIONS:
        return False
    head = words[0]
    if head in _MODALS:
        second = words[1] if len(words) > 1 else ""
        return second == "you" or (first.endswith("?") and second in _ASKED_ABOUT)
    if head in _WH:  # a wh-word alone or cut off by punctuation is surprise ("what, exactly?"), not a question
        return bool(re.match(r"\W*[^\W_]+(?:['’][^\W_]+)?\s+[^\W_]", first))
    return head in _IMPERATIVES


_LEAD_CUES = re.compile(
    r"^\s*(?:(?:quick|one|a)\s+question\b[\s,:;.!?-]*(?:for you\b[\s,:;.!?-]*)?"
    r"|(?:can|could|would|will)\s+you\s+(?:please\s+)?(?=(?:check|look|find|pull|search|open|show|tell|remind|"
    r"summari[sz]e|recap|note|write|add|make|file|create|list|read|grab|get|start|run|draft|book|send)\b))",
    re.I)


def detect_address(text: str) -> Address:
    """Whether the speaker is talking to the assistant, and the request with the address stripped.

    An addressed turn is answered and dispatched with the owner's authority, so this is strict:
      - the name opening the turn, after any fillers, then a request: "Hey Hermes, ...", "So um, Hermes, can you ...",
        "Hermes what's ...", "Wait. Hermes. How many ...?", "Hermes? Are you there?";
      - the name opening a later sentence, then "can/could/would you ...", or after a greeting ("... . Hey Hermes,
        what's ..."): "That's done. Hermes, can you open the board?";
      - "..., Hermes?" at the end, "quick question, ..." and "can you check ..." at the start.
    Accents are folded ("Hermès"). Ambient: talk *about* the assistant ("Hermes is slow", "Hermes already filed
    it?"), quotes ("he said, Hermes, stop"), lists and agenda lines ("Claude, Hermes, or Codex?", "next: Hermes.")."""
    said = " ".join((text or "").split())
    if not said:
        return Address(False)
    folded, where = _fold(said)
    names = "|".join(re.escape(_fold(n)[0]) for n in _assistant_names())
    hits = re.finditer(rf"(?<![\w'’])(?:{names})\b(?!['’]\w)(?P<sep>[\s,:;.!?…—–-]*)", folded, re.I)
    for n, m in enumerate(hits):
        if n >= _NAME_HITS:
            break
        lo = max(0, m.start() - _BEFORE_SCAN)
        before = _BEFORE_NAME.search(folded[lo: m.start()])
        if not before or (before.group("b") is None and before.start() == 0 and lo > 0):
            continue  # inside a sentence: "I told Hermes", "the Hermes plugin", "Claude, Hermes, or Codex"
        tail = said[where[m.end()]:].strip()
        if not tail:
            continue
        sep = m.group("sep")
        lead = before.group("lead") or ""
        greeted = bool(_GREETING.search(lead))
        if "?" in sep:
            ok = _asks_you(tail)  # "Hermes? Are you there?", never "Sorry, Hermes? Which one ...?"
        elif _HAIL.search(lead) and re.search(r"[,—–]", sep):
            first = _first_word(tail)  # "Hey Hermes, I need the tally", never "hey Hermes, the agent is down"
            ok = _request_like(tail) or bool(first and first not in _ABOUT | _CONJUNCTIONS | _ARTICLES)
        elif before.group("b") is None and re.search(r"[,:—–]", sep):
            # "Hermes, check ..." or a long brief that carries an explicit ask ("Hermes, here is ... file an issue ...")
            ok = _request_like(tail) or bool(ask_clauses(tail))
        elif before.group("b") is None or greeted:
            ok = _request_like(tail)  # the turn opens on the name, or "... . Hey Hermes, what's ..."
        else:
            ok = _asks_you(tail)  # a later sentence: "That's done. Hermes, can you ..."
        if ok:
            return Address(True, tail, "name")
    # "..., Hermes?" at the end (a vocative, not "... than Hermes").
    m = re.match(rf"^(?P<tail>.+?),\s*(?:{names})\s*[?.!]*$", folded, re.I)
    if m:
        return Address(True, said[: where[m.end("tail")]].strip(), "name_end")
    m = _LEAD_CUES.match(said)
    if m:
        cue = "question" if "question" in m.group(0).casefold() else "imperative"
        tail = said[m.end():].strip() if cue == "question" else said.strip()
        return Address(bool(tail), tail, cue)
    return Address(False)


# ---------------------------------------------------------------------------------------------------------------------
# Rolling transcript

@dataclass(frozen=True)
class Utterance:
    at: float
    speaker: str
    text: str


class TranscriptBuffer:
    """The last ~BUFFER_WINDOW_S seconds of what was said, at most BUFFER_MAX_CHARS characters in total."""

    def __init__(self, window_s: float = BUFFER_WINDOW_S, max_chars: int = BUFFER_MAX_CHARS,
                 clock: Callable[[], float] = time.monotonic):
        self.window_s = window_s
        self.max_chars = max_chars
        self.clock = clock
        self._items: deque[Utterance] = deque()

    def add(self, speaker: str, text: str, now: float | None = None):
        text = " ".join((text or "").split())
        if not text:
            return
        if len(text) > self.max_chars:  # a long turn keeps its most recent words
            text = "…" + text[-(self.max_chars - 1):]
        self._items.append(Utterance(self.clock() if now is None else now, speaker, text))
        self._prune(now)

    def _prune(self, now: float | None = None):
        now = self.clock() if now is None else now
        while self._items and now - self._items[0].at > self.window_s:
            self._items.popleft()
        while self._items and self.chars() > self.max_chars:
            self._items.popleft()

    def chars(self) -> int:
        return sum(len(u.text) for u in self._items)

    def entries(self, now: float | None = None) -> list[Utterance]:
        self._prune(now)
        return list(self._items)

    def clear(self):
        self._items.clear()

    def text(self, max_bytes: int = MAX_CONTEXT_BYTES, now: float | None = None) -> str:
        """"speaker: words" lines, oldest first, the newest kept when the UTF-8 size exceeds max_bytes."""
        lines: list[str] = []
        size = 0
        for u in reversed(self.entries(now)):
            line = f"{u.speaker}: {u.text}"
            n = len(line.encode("utf-8")) + (1 if lines else 0)
            if size + n > max_bytes:
                room = max_bytes - size - (1 if lines else 0)
                if room > 16 and not lines:  # a single oversized line: keep its tail within the bound
                    tail = line.encode("utf-8")[-(room - 3):].decode("utf-8", "ignore")
                    lines.append("…" + tail)
                break
            lines.append(line)
            size += n
        return "\n".join(reversed(lines))


# ---------------------------------------------------------------------------------------------------------------------
# Notes

@dataclass(frozen=True)
class Note:
    kind: str
    text: str
    speaker: str
    ts: float = field(default_factory=time.time)

    def event(self) -> dict:
        return {"type": "session.mode.note", "kind": self.kind, "text": self.text, "speaker": self.speaker,
                "ts": round(self.ts, 3)}

    def record(self, mode: str) -> dict:
        return {"ts": round(self.ts, 3), "kind": self.kind, "text": self.text, "speaker": self.speaker, "mode": mode}


# Explicit asks: the owner tells the assistant to make, file, add or remember something. Built from parts so spoken
# variants ("add that to the backlog", "get a ticket going for ...", "track that as an action item") share one rule.
_ITEM = (r"(?:project|repo|card|ticket|issue|bug|task|todo|to-?do|kanban card|note|reminder|action item|"
         r"follow[- ]?up|item)")
_THING = r"(?:that|this|it|these|those|them)"
_LIST = (r"(?:the|my|our)\s+(?:(?:kanban|project|task|todo|to-?do|action|running|shopping)\s+)?"
         r"(?:board|list|backlog|kanban|tracker|todos|to-?dos|tasks|items)")
_STRONG_LIST = (r"(?:the|my|our)\s+(?:backlog|kanban(?:\s+board)?|tracker|(?:task|todo|to-?do|action)\s+"
                r"(?:list|board)|todos|to-?dos)")
_ASK = re.compile(
    r"\b(?:"
    # "make a card for ...", "create a new ticket about ...", "make me a reminder to ..."
    rf"(?:make|create|start|spin up|set up|open|write|draft)\s+(?:me\s+|us\s+)?(?:a|an|the)?\s*(?:new\s+|quick\s+)?"
    rf"{_ITEM}\s+(?:for|about|to|on|called|that|saying)\b"
    # "file an issue", "open a bug", "log a ticket"
    r"|(?:file|open|log|raise|cut)\s+(?:a|an)?\s*(?:new\s+)?(?:issue|bug|ticket|card)\b"
    # "add a task ...", "set a reminder ..."
    r"|add\s+(?:a|an)?\s*(?:new\s+)?(?:task|todo|to-?do|card|item|ticket|reminder|action item)\b"
    r"|set\s+(?:me\s+)?(?:a|an)\s+reminder\b"
    r"|remind\s+(?:me|us)\s+(?:to|about)\b"
    # "get a ticket going for ...", "get a card up for ..."
    rf"|(?:get|start|have)\s+(?:a|an)\s+(?:new\s+)?{_ITEM}\s+(?:going|started|opened|open|up|in)\b"
    # "add that to the backlog", "put it on my list", "throw that on the kanban board"
    rf"|(?:add|put|throw|stick|toss|drop|slap|pop|move|get|stuff)\s+{_THING}\s+(?:on|onto|in|into|to)\s+{_LIST}\b"
    # "add the hinge redesign to the backlog" (a named thing only with an unambiguous list)
    rf"|(?:add|put|throw|stick|toss|pop|move)\s+(?:[\w'-]+\s+){{1,6}}?(?:on|onto|in|into|to)\s+{_STRONG_LIST}\b"
    # "write that down as a todo", "track that as an action item", "note it as a follow-up"
    rf"|(?:track|log|capture|record|mark|save|keep|add|note|write|jot|flag|list|file|put)\s+{_THING}\s+"
    rf"(?:down\s+)?as\s+(?:a|an)\s+(?:new\s+)?{_ITEM}\b"
    rf"|(?:write|jot|note|put|get|take)\s+{_THING}\s+down\s+(?:on|in)\s+{_LIST}\b"
    # "make that a card", "turn it into a ticket"
    rf"|(?:make|turn)\s+{_THING}\s+(?:into\s+)?(?:a|an)\s+(?:new\s+)?(?:card|ticket|todo|to-?do|task|issue|action item)\b"
    # "we need a card for ..., can you make one?"
    rf"|(?:we|i)\s+(?:need|want|could use)\s+(?:a|an)\s+(?:new\s+)?{_ITEM}\s+(?:for|about|to|on)\b.*?"
    r"\b(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:make|create|file|open|add|start|write|set up)\s+"
    r"(?:one|it|that)\b"
    r")",
    re.I)
# The words just before a match that make it no ask: past or hypothetical ("I already filed ...", "did you add it",
# "what if we made a card"), negated ("don't add that"), or the speaker doing it ("I'll make a note").
_NOT_ASK = re.compile(
    r"(?:\b(?:did|didn't|have|haven't|has|hasn't|had|already|never|if|when|whether|once|after|before|don't|do not|"
    r"not|no need to|without|forgot to|meant to|tried to|used to|what if|remember when)\b(?:\s+\S+){0,3}\s*"
    r"|\b(?:we|i|they|he|she|you|someone|somebody|people)\s+(?:could|might|would|should|may|ought to|can)\b"
    r"(?:\s+(?:maybe|probably|just|also|always|totally|still))?\s*"
    r"|\b(?:should|shall|do|did)\s+(?:we|i|they|he|she)\s+"
    r"|(?:\b(?:i|we|they|he|she|you)'ll|\bi will|\bi'm (?:going to|gonna)|\blet me)\s+(?:just\s+|also\s+|go\s+)?"
    r"|\b(?:i|we|he|she|they|you|someone|somebody)\s+(?:just\s+|already\s+|also\s+)?"
    # someone else's plan or duty: "Mike will make ...", "I'd file ...", "he wants to add ...", "told me to open ..."
    r"|\b[\w']+\s+(?:will|would|could|might|should|may|must|can|shall)\s+(?:[\w']+\s+)?"
    r"|\b[\w]+'d\s+(?:[\w']+\s+)?"
    r"|\b(?:wants?|wanted|needs?|needed|plans?|planned|going|has|have|had|asked|asks|asking|told|tells|tried|tries|"
    r"forgot|meant|likes?|hates?|used|supposed|refuses?|offered|promised|decided|agreed)\s+(?:[\w']+\s+)?to\s+"
    r")$")
_PLEASE_YOU = re.compile(r"\b(?:(?:can|could|would|will|won't)\s+you|can\s+we|(?:want|need|like)\s+you\s+to)\s+"
                         r"(?:please\s+)?(?:just\s+|maybe\s+|also\s+|quickly\s+)?$")
# A clause that ends on another person's name is said to them: "Can you add that to the list, Sam?"
_TO_SOMEONE = re.compile(r",\s*(?P<name>[A-Z][a-z]+)\s*[?.!]*$")
# A clause that reports someone else's words: "Add it to the backlog, he said, but he never did."
_REPORTED = re.compile(r"[,—–]\s*(?:he|she|they|someone|somebody|[A-Z][a-z]+)\s+(?:said|says|told|tells|asked|asks|wrote|"
                       r"goes|went)\b")


def _is_ask(clause: str) -> bool:
    if _REPORTED.search(clause):
        return False
    to = _TO_SOMEONE.search(clause)
    if to and _fold(to.group("name").casefold())[0] not in {_fold(n)[0] for n in _assistant_names()}:
        return False
    for m in _ASK.finditer(clause):
        before = re.split(r"[,;:—–]", clause[max(0, m.start() - 80): m.start()])[-1].casefold().replace("’", "'")
        window = " ".join(re.findall(r"[^\W_]+(?:'[^\W_]+)?", before))
        window = f"{window} " if window else ""
        if window and _NOT_ASK.search(window) and not _PLEASE_YOU.search(window):
            continue
        return True
    return False


_DECISION = re.compile(
    r"(?:^|\b)(?:(?:ok(?:ay)?|so|alright|right)[\s,]+)*"
    r"(?:let'?s|we(?:'ll| will)|we(?:'re| are) going to|we decided(?: to)?|decision(?: is)?:?|agreed:?|final call:?)"
    r"\s+(?:go with|use|do|ship|keep|pick|stick with|drop|build|cut|choose|launch|move)\b",
    re.I)
_IDEA = re.compile(
    r"\b(?:what if|idea:|(?:one|an|my|the) idea (?:is|would be)|we could|maybe we (?:should|could)|how about|"
    r"it would be (?:cool|nice|great|useful) if|i wonder if|imagine if)\b",
    re.I)


def _address_lead() -> re.Pattern:
    names = "|".join(re.escape(n) for n in _assistant_names())
    return re.compile(rf"^(?:{_FILLER}\b[\s,.!?…—–-]*)*(?:{names})\b[\s,:;.!?—–-]*", re.I)


def _clauses(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?;])\s+|\n+", text or "")
    return [" ".join(p.split()) for p in parts if p and p.strip()]


def _clip(text: str, limit: int = MAX_NOTE_CHARS) -> str:
    text = " ".join(text.split()).strip(" ,;")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def ask_clauses(text: str) -> list[str]:
    """Every clause of a turn that carries an explicit ask ("file an issue for ..."), in order."""
    return [c for c in _clauses(text) if _is_ask(c)]


def extract_notes(text: str, speaker: str, *, owner: bool, now: float | None = None) -> list[Note]:
    """Ideas, decisions and (owner only) explicit asks in one utterance, one note per clause at most.
    The whole utterance is scanned, so an ask at the end of a very long turn is never lost."""
    ts = time.time() if now is None else now
    notes: list[Note] = []
    lead = _address_lead()
    for clause in _clauses(text):
        clean = lead.sub("", clause)
        if owner and _is_ask(clean):
            notes.append(Note("ask", _clip(clean), speaker, ts))
        elif _DECISION.search(clean):
            notes.append(Note("decision", _clip(clean), speaker, ts))
        elif _IDEA.search(clean):
            notes.append(Note("idea", _clip(clean), speaker, ts))
    return notes


def brainstorm_dir() -> Path:
    return Path(os.environ.get("Z0LIVE_BRAINSTORM_DIR",
                               os.path.expanduser("~/.local/share/z0live/brainstorms"))).expanduser()


class BrainstormStore:
    """One append-only JSONL file per call (<dir>/<call id>.jsonl). Each note is one write of one line on an O_APPEND
    descriptor, so concurrent writers never interleave partial lines. The directory is resolved at write time."""

    def __init__(self, call_id: str, directory: Path | None = None):
        self.call_id = re.sub(r"[^A-Za-z0-9_.-]", "_", call_id or "call")[:120] or "call"
        self.directory = directory
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return (self.directory or brainstorm_dir()) / f"{self.call_id}.jsonl"

    def append(self, record: dict) -> bool:
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        path = self.path
        try:
            with self._lock:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, line)
                finally:
                    os.close(fd)
            return True
        except OSError as exc:
            LOG.warning("brainstorm note not saved: %s", type(exc).__name__)
            return False

    def read(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as f:
                return [json.loads(ln) for ln in f if ln.strip()]
        except (OSError, ValueError):
            return []


# ---------------------------------------------------------------------------------------------------------------------
# Long turns and topic

def bound_request(text: str, limit: int = MAX_REQUEST_CHARS) -> str:
    """The request within `limit` characters: a long turn keeps its lead, every explicit ask clause and its tail, so
    the ask a speaker makes at the end of a multi-thousand-character turn is never truncated away."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    asks = "; ".join(ask_clauses(text))
    asks = asks[: limit // 3]
    marker = f" … [explicit asks: {asks}] … " if asks else " … "
    room = max(0, limit - len(marker))
    head = room // 2
    tail = room - head
    return (text[:head].rstrip() + marker + text[-tail:].lstrip())[:limit] if tail else (text[:head] + marker)[:limit]


def brainstorm_topic(call_id: str, started_wall: float | None = None) -> tuple[str, str]:
    """(group key, label) of the one call-scoped topic every brainstorm request goes to: passing words ("tokens",
    "phones", "dash") never flip the topic mid-brainstorm."""
    short = hashlib.sha256((call_id or "").encode("utf-8")).hexdigest()[:8]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() if started_wall is None else started_wall))
    return f"brainstorm-{short}", f"brainstorm {when} {short}"


# ---------------------------------------------------------------------------------------------------------------------
# Per-call session

@dataclass(frozen=True)
class TurnDecision:
    """What the controller does with one finished owner turn.

    kind: "command" (a mode switch: no request, no answer), "addressed" (dispatch `request`: the bounded words after
    the address), "ambient" (buffered and mined for `notes`; never answered or delegated) or "active" (active mode:
    the call's normal path, untouched)."""
    kind: str
    request: str = ""
    notes: tuple[Note, ...] = ()
    mode_event: dict | None = None

    @property
    def ambient(self) -> bool:
        return self.kind == "ambient"

    @property
    def silent(self) -> bool:
        """No answer and no delegation for this turn."""
        return self.kind in ("ambient", "command")


class ListenSession:
    """Mode state, rolling transcript, notes and the stale-reply check for one call."""

    def __init__(self, call_id: str, *, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time, store: BrainstormStore | None = None,
                 started_wall: float | None = None):
        self.call_id = call_id
        self.clock = clock
        self.wall = wall
        self.mode = ACTIVE
        self.epoch: int = 0
        self._remote_epoch: int = -1
        self.buffer = TranscriptBuffer(clock=lambda: self.clock())
        self.store = store or BrainstormStore(call_id)
        self.topic = brainstorm_topic(call_id, started_wall)
        self.pending_request: str | None = None  # an addressed turn not yet dispatched
        self.pending_context = ""  # the rolling transcript as it was when that turn was addressed
        self.contexts: OrderedDict[str, str] = OrderedDict()  # did -> transcript context for its Hermes prompt
        self.started: OrderedDict[str, float] = OrderedDict()  # did -> request start (clock)
        self.last_kind = ""  # the latest owner turn's TurnDecision.kind
        self._seen: set[str] = set()

    @property
    def quiet(self) -> bool:
        return self.mode in QUIET_MODES

    def state_event(self) -> dict:
        return {"type": "session.mode.state", "mode": self.mode, "epoch": self.epoch, "ts": round(self.wall(), 3)}

    def set_mode(self, mode: str, *, epoch: int | None = None) -> bool:
        """Switch modes; True when the mode changed. Tracks remote and local epochs monotonically."""
        has_epoch = type(epoch) is int
        if has_epoch and epoch < self._remote_epoch:
            return False
        mode = normalize_mode(mode) or ""
        if mode not in MODES:
            return False
        if has_epoch:
            self._remote_epoch = epoch
            if epoch > self.epoch:
                self.epoch = epoch
        if mode == self.mode:
            return False
        if not has_epoch:
            self.epoch += 1
        if is_quiet(mode) != self.quiet:
            self.buffer.clear()
            self.pending_request, self.pending_context = None, ""
        self.mode = mode
        return True

    def owner_turn(self, text: str) -> TurnDecision:
        """Decide one finished turn of the owner's own speech (never call this with guest text)."""
        command = parse_command(text)
        if command:
            # "just listen" while paired keeps the meeting pairing; only "active" leaves it
            target = PAIRED if command == LISTENING and self.mode == PAIRED else command
            changed = self.set_mode(target)
            return self._decided(TurnDecision("command", mode_event=self.state_event() if changed else None))
        if not self.quiet:
            return self._decided(TurnDecision("active"))
        address = detect_address(text)
        if address.addressed and address.tail:
            # the context is what was heard before this turn; the request itself carries this turn's words
            self.pending_context = self.buffer.text(MAX_CONTEXT_BYTES)
            self.pending_request = bound_request(address.tail)
            self.buffer.add("owner", text)
            return self._decided(TurnDecision("addressed", request=self.pending_request))
        self.buffer.add("owner", text)
        return self._decided(TurnDecision("ambient", notes=tuple(self.capture(text, "owner", owner=True))))

    def _decided(self, decision: TurnDecision) -> TurnDecision:
        self.last_kind = decision.kind
        return decision

    def holds_delegation(self) -> bool:
        """True when the voice's own delegations must go through this mode (quiet modes, and a mode-command turn)."""
        return self.quiet or self.last_kind == "command"

    def guest_context(self, text: str, speaker: str = "guest") -> list[Note]:
        """Guest words (context only): buffered and mined for ideas/decisions; never a command, ask or dispatch."""
        if not self.quiet:
            return []
        label = re.sub(r"[^\w .-]", "", str(speaker or "guest"))[:24].strip() or "guest"
        if label.casefold() == "owner":  # a guest payload can never speak as the owner
            label = "guest"
        self.buffer.add(label, text)
        return self.capture(text, label, owner=False)

    def capture(self, text: str, speaker: str, *, owner: bool) -> list[Note]:
        out = []
        for note in extract_notes(text, speaker, owner=owner, now=self.wall()):
            key = f"{note.kind}:{_words(note.text)}"
            if key in self._seen:
                continue
            self._seen.add(key)
            self.store.append(note.record(self.mode))
            out.append(note)
        return out

    def claim_dispatch(self, did=None) -> str | None:
        """The addressed turn's request, once (later delegations for the same turn join it). The transcript context
        heard before it is kept for `did`'s Hermes prompt (context_for), never put in the request: keyword routers
        (status answers, topics, TV, lanes) read the request, and passing words must not steer them."""
        request, self.pending_request = self.pending_request, None
        if request is not None and did and self.pending_context:
            self.contexts[str(did)] = self.pending_context
            while len(self.contexts) > 32:
                self.contexts.popitem(last=False)
        self.pending_context = "" if request is not None else self.pending_context
        return request

    def context_for(self, did) -> str:
        """The bounded (<= MAX_CONTEXT_BYTES) rolling transcript block for a dispatched request's Hermes prompt."""
        text = self.contexts.get(str(did), "") if did else ""
        return f"Heard on the call just before (listening mode, last {int(BUFFER_WINDOW_S)} s):\n{text}" if text else ""

    def mark_started(self, did, at: float | None = None):
        if not did:
            return
        self.started[str(did)] = self.clock() if at is None else at
        self.started.move_to_end(str(did))
        while len(self.started) > DISPATCH_MEMORY:
            self.started.popitem(last=False)

    def stale(self, did) -> bool:
        at = self.started.get(str(did)) if did else None
        return at is not None and self.clock() - at > LISTEN_STALE_TTL_S

    def speech_verdict(self, did, *, final: bool = False) -> str:
        """"speak", "note" (a stale final answer becomes a summary note) or "drop" for a line the call would say.
        Active mode always speaks. Quiet modes speak only for a request this call dispatched less than
        LISTEN_STALE_TTL_S ago; progress lines, cards and other unsolicited speech are dropped."""
        if not self.quiet:
            return "speak"
        if did is None or str(did) not in self.started:
            return "drop"
        if self.stale(did):
            return "note" if final else "drop"
        return "speak"

    def summary(self, text: str) -> Note | None:
        """A stale answer as a durable summary note (persisted), or None when it carries nothing."""
        text = _clip(text or "", 600)
        if not text:
            return None
        note = Note("summary", text, "assistant", self.wall())
        self.store.append(note.record(self.mode))
        return note
