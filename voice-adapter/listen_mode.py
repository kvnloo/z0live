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
  out  {"type": "session.mode.candidate", "status": ..., "id": ..., "kind": "answer"|"ask", ...}  (a ghost card)
  in   {"type": "session.mode.candidate.act", "id": ..., "action": "accept"|"dismiss", "epoch"?: <int>}  (owner only)

Ghost cards: in a quiet mode a late agent answer or an explicit owner ask never speaks on its own. It becomes a
silent candidate (CandidateBook) the owner accepts (the answer is spoken once, the ask is dispatched once) or dismisses.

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


NATURAL_ENTER_WINDOW_WORDS = 14  # natural enter cues must sit in the first 14 words of the turn
# The owner calls the voice by the model's name too (GPT, you can be quiet); these join the configured names for
# the vocative quiet cue only.
_VOCATIVE_EXTRA = ("gpt", "chatgpt")
# Lead words that make a mid-sentence "you can be quiet" a statement about someone, not an instruction.
_QUIET_HEDGES = (r"(?<!\bif )(?<!\bwhen )(?<!\bthat )(?<!\bhow )(?<!\bwhether )(?<!\bbecause )(?<!\bunless )"
                 r"(?<!\buntil )(?<!\bso )(?<!\bthink )(?<!\bhope )(?<!\bwish )(?<!\bknow )(?<!\bsay )(?<!\bthey )"
                 r"(?<!\bwe )(?<!\bhe )(?<!\bshe )")


def _natural_enter_pattern() -> re.Pattern:
    names = "|".join(re.escape(n) for n in _assistant_names())
    return re.compile(
        rf"^(?:(?:hey|hi|ok|okay|yo|uh|um|yeah|so|no|{names})\s+)*"
        r"(?:(?:can|could|will|would)\s+you\s+(?:please\s+|just\s+|uh\s+|um\s+)*"
        r"(?:listen(?!\s+(?:to|in|on)\b)|keep\s+listening(?!\s+to\b)|be\s+quiet|stay\s+quiet)\b"
        r"|you\s+can\s+(?:just\s+)?(?:be|stay)\s+quiet\b)"
        r"|\b(?:you\s+(?:can|could)\s+(?:just\s+)?|just\s+)keep\s+listening\b(?!\s+to\b)|\byou\s+don'?t\s+have\s+to\s+talk\b")


def _vocative_quiet_pattern() -> re.Pattern:
    """The assistant's name right before a quiet instruction, anywhere in a turn (GPT, you can be quiet again).
    An unnamed mid-turn "you can be quiet" only counts with an explicit again / duration tail."""
    names = "|".join(re.escape(n) for n in (*_assistant_names(), *_VOCATIVE_EXTRA))
    quiet = r"(?:you\s+can\s+(?:just\s+)?|(?:can|could|will|would)\s+you\s+(?:please\s+|just\s+)*)(?:be|stay)\s+quiet\b"
    return re.compile(
        rf"\b(?:{names})\s+(?:please\s+)?{quiet}"
        rf"|{_QUIET_HEDGES}\byou\s+can\s+(?:just\s+)?(?:be|stay)\s+quiet\s+(?:again|for\s+now|for\s+a\s+(?:bit|while|minute))\b")


def parse_command(text: str) -> str | None:
    """"listening" or "active" for a short, standalone mode command ("Hermes, listen mode." / "back to active please");
    None for anything else. A sentence that merely mentions a mode ("we should add a listen mode to the app") never
    matches: the whole utterance must be the command, at most COMMAND_MAX_WORDS words."""
    words = _words(text)
    if words and (_natural_enter_pattern().search(" ".join(words.split()[:NATURAL_ENTER_WINDOW_WORDS]))
                  or _vocative_quiet_pattern().search(words)):
        return LISTENING  # natural enter cues work inside longer turns; they never exit listening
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


_LEAD_CUES = re.compile(
    r"^\s*(?:(?:quick|one|a)\s+question\b[\s,:;.!?-]*(?:for you\b[\s,:;.!?-]*)?"
    r"|(?:can|could|would|will)\s+you\s+(?:please\s+)?(?=(?:check|look|find|pull|search|open|show|tell|remind|"
    r"summari[sz]e|recap|note|write|add|make|file|create|list|read|grab|get|start|run|draft|book|send)\b))",
    re.I)


def detect_address(text: str) -> Address:
    """Whether the speaker is talking to the assistant, and the request with the address stripped.

    Addressed: "Hey Hermes, ...", "Hermes, ...", "..., Hermes?", "quick question, ...", "can you check ...".
    Ambient: everything else, including talk *about* the assistant ("I told Hermes yesterday ...")."""
    said = " ".join((text or "").split())
    if not said:
        return Address(False)
    names = "|".join(re.escape(n) for n in _assistant_names())
    sep = r"[\s,:;.!?—-]*"
    # "Hey Hermes, ..." anywhere: the request is what follows the call-out.
    m = re.search(rf"(?:^|[\s,.;!?])(?:hey|hi|ok|okay|yo)[\s,]+(?:{names})\b{sep}(?P<tail>.*)$", said, re.I)
    if m:
        return Address(True, m.group("tail").strip(), "name")
    # "Hermes, ..." at the start.
    m = re.match(rf"^(?:{names})\b{sep}(?P<tail>.*)$", said, re.I)
    if m and (m.group("tail") or "").strip():
        return Address(True, m.group("tail").strip(), "name")
    # "..., Hermes?" at the end (a vocative, not "... than Hermes").
    m = re.match(rf"^(?P<tail>.+?),\s*(?:{names})\s*[?.!]*$", said, re.I)
    if m:
        return Address(True, m.group("tail").strip(), "name_end")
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
    full: str = field(default="", compare=False, repr=False)  # an ask's whole clause (<= MAX_REQUEST_CHARS)

    def event(self) -> dict:
        return {"type": "session.mode.note", "kind": self.kind, "text": self.text, "speaker": self.speaker,
                "ts": round(self.ts, 3)}

    def record(self, mode: str) -> dict:
        return {"ts": round(self.ts, 3), "kind": self.kind, "text": self.text, "speaker": self.speaker, "mode": mode}


_ASK = re.compile(
    r"\b(?:(?:make|create|start|spin up|set up|open)\s+(?:a|an|the)?\s*(?:new\s+)?"
    r"(?:project|repo|card|ticket|issue|task|todo|to-do|kanban card)\s+(?:for|about|to|on|called|that)\b"
    r"|(?:file|open|log|raise)\s+(?:a|an)?\s*(?:new\s+)?(?:issue|bug|ticket|card)\b"
    r"|add\s+(?:a|an)?\s*(?:new\s+)?(?:task|todo|to-do|card|item|ticket)\b"
    r"|remind me to\b"
    r"|put\s+(?:that|this|it)\s+on\s+the\s+(?:board|list|backlog|kanban)\b)",
    re.I)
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
    return re.compile(rf"^(?:(?:hey|hi|ok|okay)[\s,]+)?(?:{names})\b[\s,:;.!?-]*", re.I)


def _clauses(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?;])\s+|\n+", text or "")
    return [" ".join(p.split()) for p in parts if p and p.strip()]


def _clip(text: str, limit: int = MAX_NOTE_CHARS) -> str:
    text = " ".join(text.split()).strip(" ,;")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def ask_clauses(text: str) -> list[str]:
    """Every clause of a turn that carries an explicit ask ("file an issue for ..."), in order."""
    return [c for c in _clauses(text) if _ASK.search(c)]


def extract_notes(text: str, speaker: str, *, owner: bool, now: float | None = None) -> list[Note]:
    """Ideas, decisions and (owner only) explicit asks in one utterance, one note per clause at most.
    The whole utterance is scanned, so an ask at the end of a very long turn is never lost."""
    ts = time.time() if now is None else now
    notes: list[Note] = []
    lead = _address_lead()
    for clause in _clauses(text):
        clean = lead.sub("", clause)
        if owner and _ASK.search(clean):
            notes.append(Note("ask", _clip(clean), speaker, ts, full=bound_request(clean)))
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
        self.requests: OrderedDict[str, str] = OrderedDict()  # did -> its request (bounded), for a ghost card
        self.last_kind = ""  # the latest owner turn's TurnDecision.kind
        self._seen: set[str] = set()
        self.candidates = CandidateBook(wall=lambda: self.wall())  # ghost cards (silent candidates)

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
        if command == LISTENING and self.mode == LISTENING and len(_words(text).split()) > COMMAND_MAX_WORDS:
            command = None  # already quiet: a long turn that merely contains an enter cue is still mined for notes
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
            self.keep_context(str(did), self.pending_context)
        self.pending_context = "" if request is not None else self.pending_context
        return request

    def context_for(self, did) -> str:
        """The bounded (<= MAX_CONTEXT_BYTES) rolling transcript block for a dispatched request's Hermes prompt."""
        text = self.contexts.get(str(did), "") if did else ""
        return f"Heard on the call just before (listening mode, last {int(BUFFER_WINDOW_S)} s):\n{text}" if text else ""

    def mark_started(self, did, at: float | None = None, request: str = ""):
        if not did:
            return
        self.started[str(did)] = self.clock() if at is None else at
        self.started.move_to_end(str(did))
        while len(self.started) > DISPATCH_MEMORY:
            self.started.popitem(last=False)
        if request:  # the words a late answer's ghost card shows as its request
            self.requests[str(did)] = request[:MAX_CANDIDATE_REQUEST_CHARS]
            self.requests.move_to_end(str(did))
            while len(self.requests) > DISPATCH_MEMORY:
                self.requests.popitem(last=False)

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

    # --- ghost cards (silent candidates) ---

    def candidate(self, kind: str, text: str, *, preview: str = "", request: str = "", did=None,
                  busy: bool = False) -> Candidate | None:
        """Hold an answer or an explicit owner ask as a silent candidate (persisted); None when it carries nothing
        or the same words are already waiting."""
        cand = self.candidates.add(kind, text, preview=preview, request=request, did=did, epoch=self.epoch, busy=busy)
        if cand:
            if kind == "ask" and (heard := self.buffer.text(MAX_CONTEXT_BYTES)):
                self.keep_context(cand.dispatch_id, heard)  # what was said around the ask, for its Hermes prompt
            self.record_candidate(cand)
        return cand

    def check_candidate(self, cid, action, *, epoch=None, has_epoch: bool = False) -> tuple[Candidate | None, str]:
        """(candidate, "ok") when `action` may be applied, else (None, why); nothing changes either way."""
        return self.candidates.check(cid, action, epoch=epoch, has_epoch=has_epoch)

    def settle_candidate(self, cand: Candidate, action: str):
        """Apply a checked accept/dismiss (after the speech or dispatch it promised happened) and persist it."""
        self.candidates.settle(cand, action)
        self.record_candidate(cand)

    def act_candidate(self, cid, action, *, epoch=None, has_epoch: bool = False) -> tuple[Candidate | None, str]:
        cand, why = self.check_candidate(cid, action, epoch=epoch, has_epoch=has_epoch)
        if cand:
            self.settle_candidate(cand, action)
        return cand, why

    def reveal_candidates(self) -> list[Candidate]:
        shown = self.candidates.reveal()
        for cand in shown:
            self.record_candidate(cand)
        return shown

    def record_candidate(self, cand: Candidate):
        """One line per transition; the card's words go to disk once at most, on its first shown line."""
        words = cand.status == SHOWN and not cand.text_logged
        cand.text_logged = cand.text_logged or words
        self.store.append(cand.record(self.mode, words=words))

    def keep_context(self, did: str, text: str):
        self.contexts[str(did)] = text
        self.contexts.move_to_end(str(did))
        while len(self.contexts) > 32:
            self.contexts.popitem(last=False)


# ---------------------------------------------------------------------------------------------------------------------
# Ghost cards: silent candidates the owner accepts or dismisses
#
#   out  {"type": "session.mode.candidate", "status": "shown"|"withheld"|"accepted"|"dismissed", "id": <str>,
#         "kind": "answer"|"ask", "preview": <<= 280 chars>, "request": <bounded>, "epoch": <int>, "ts": <unix s>}
#   in   {"type": "session.mode.candidate.act", "id": <str>, "action": "accept"|"dismiss", "epoch"?: <int>}
#        (owner/bot channel only)
#
# withheld/shown -> accepted | dismissed; withheld -> shown once nobody is talking. accepted and dismissed are final.

SHOWN, WITHHELD, ACCEPTED, DISMISSED = "shown", "withheld", "accepted", "dismissed"
CANDIDATE_KINDS = ("answer", "ask")
CANDIDATE_ACTIONS = {"accept": ACCEPTED, "dismiss": DISMISSED}
CANDIDATE_MEMORY = 32  # candidates kept per call; the oldest is forgotten (an act on it is then "unknown")
MAX_CANDIDATE_REQUEST_CHARS = 600
MAX_HELD_CHARS = 4000  # the held answer spoken on accept


@dataclass
class Candidate:
    id: str
    kind: str
    preview: str
    request: str
    epoch: int
    text: str = ""  # the held answer (kind "answer") or the ask to dispatch (kind "ask")
    did: str | None = None
    status: str = SHOWN
    ts: float = 0.0
    text_logged: bool = False

    @property
    def final(self) -> bool:
        return self.status in (ACCEPTED, DISMISSED)

    @property
    def dispatch_id(self) -> str:
        """The delegation id an accepted ask runs as (its transcript context is kept under it)."""
        return f"cand-{self.id}"

    def event(self) -> dict:
        return {"type": "session.mode.candidate", "status": self.status, "id": self.id, "kind": self.kind,
                "preview": self.preview, "request": self.request, "epoch": self.epoch, "ts": round(self.ts, 3)}

    def refused(self, why: str) -> dict:
        """The card as it is now, with why an act on it was refused (sent back so the owner's page can show it)."""
        return {**self.event(), "refused": why}

    def record(self, mode: str, *, words: bool = False) -> dict:
        return {"ts": round(self.ts, 3), "kind": "candidate", "status": self.status, "id": self.id,
                "candidate": self.kind, "epoch": self.epoch, "mode": mode, **({"text": self.preview} if words else {})}


def refused_unknown(cid: str, why: str, wall: float) -> dict:
    """The answer to an act on a card this call does not have (never had, or forgot): drop it."""
    return {"type": "session.mode.candidate", "status": "unknown", "id": cid, "refused": why, "ts": round(wall, 3)}


def candidate_meta(event: dict) -> dict:
    """A session.mode.candidate event for traces: metadata and sizes, never the card's words."""
    return {**{k: event[k] for k in ("type", "status", "id", "kind", "epoch", "refused") if k in event},
            "preview_chars": len(str(event.get("preview") or "")),
            "request_chars": len(str(event.get("request") or ""))}


class CandidateBook:
    """The call's ghost cards: ids, a bounded memory, epoch checks and the one-way state machine. Pure: the caller
    sends the events and does the speaking or dispatching that an accepted candidate asks for."""

    def __init__(self, *, wall: Callable[[], float] = time.time, memory: int = CANDIDATE_MEMORY):
        self.wall = wall
        self.memory = memory
        self.items: OrderedDict[str, Candidate] = OrderedDict()

    def add(self, kind: str, text: str, *, preview: str = "", request: str = "", did=None, epoch: int = 0,
            busy: bool = False) -> Candidate | None:
        text = (text or "").strip()[:MAX_HELD_CHARS]
        if kind not in CANDIDATE_KINDS or not text:
            return None
        key = _words(text)
        if any(c.kind == kind and not c.final and _words(c.text) == key for c in self.items.values()):
            return None
        cand = Candidate(id="c" + os.urandom(6).hex(), kind=kind, preview=_clip(preview or text),
                         request=_clip(request or "", MAX_CANDIDATE_REQUEST_CHARS), epoch=epoch, text=text,
                         did=str(did) if did else None, status=WITHHELD if busy else SHOWN, ts=self.wall())
        self.items[cand.id] = cand
        while len(self.items) > self.memory:
            self.items.popitem(last=False)
        return cand

    def get(self, cid) -> Candidate | None:
        return self.items.get(cid) if isinstance(cid, str) else None

    def withheld(self) -> bool:
        return any(c.status == WITHHELD for c in self.items.values())

    def pending(self) -> list[Candidate]:
        return [c for c in self.items.values() if not c.final]

    def reveal(self) -> list[Candidate]:
        """Every withheld candidate becomes shown (call when nobody is talking)."""
        out = []
        for cand in self.items.values():
            if cand.status == WITHHELD:
                cand.status, cand.ts = SHOWN, self.wall()
                out.append(cand)
        return out

    def check(self, cid, action, *, epoch=None, has_epoch: bool = False) -> tuple[Candidate | None, str]:
        """(candidate, "ok") when the act may be applied, or (None, why) with nothing changed: "action", "unknown",
        "epoch" (a stated epoch that is not the card's own, echoed back) or "final" (already accepted or dismissed)."""
        if not isinstance(action, str) or action not in CANDIDATE_ACTIONS:
            return None, "action"
        cand = self.get(cid)
        if cand is None:
            return None, "unknown"
        if has_epoch and (type(epoch) is not int or epoch != cand.epoch):
            return None, "epoch"
        if cand.final:
            return None, "final"
        return cand, "ok"

    def settle(self, cand: Candidate, action: str):
        cand.status, cand.ts = CANDIDATE_ACTIONS[action], self.wall()

    def act(self, cid, action, *, epoch=None, has_epoch: bool = False) -> tuple[Candidate | None, str]:
        """check() then settle(): (candidate, "ok") after an accept or dismiss, or (None, why) with nothing changed."""
        cand, why = self.check(cid, action, epoch=epoch, has_epoch=has_epoch)
        if cand:
            self.settle(cand, action)
        return cand, why
