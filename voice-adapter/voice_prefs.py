"""Voice preferences from conversation: "switch to a deeper voice", "talk faster", "be concise",
"don't read ID numbers to me", "use the clip I sent".

Delivery rules and audio clip requests are separate. A clip request is recorded as pending; it never
selects a voice. Delivery rules are bounded and deduplicated.

One shared file (~/.config/z0live/voices.json, the same file that holds the guest voice) keeps the primary
voice per engine plus speed and style. Realtime sessions cannot swap voice mid-session, so a change applies
from the next call; speed and style go into that call's persona. Kevin's words are kept verbatim in a short
history. Every write backs the old file up first and merges, so the guest key (and anything else) survives.

Stdlib only: imported by mobile_live (phone path), grok_leg, the Hermes plugin and desktop core.py by path.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from pathlib import Path

FILE = Path(os.environ.get("Z0LIVE_VOICES_FILE", str(Path.home() / ".config/z0live/voices.json")))
PREVIEW_DIR = Path(os.environ.get("Z0LIVE_VOICE_PREVIEWS", str(Path.home() / ".local/share/z0live/voice-previews")))
KEEP_BACKUPS = 10
HISTORY = 20

# Preset voices each engine accepts. gpt-live: the ChatGPT voices (help.openai.com/en/articles/20001274, the
# nine the subscription endpoint takes, as bidi_protocol.VOICES); realtime: gpt-realtime; grok: xAI Voice.
VOICES = {
    "gpt-live": {"arbor": "easygoing and versatile", "breeze": "animated and earnest", "cove": "composed and direct",
                 "ember": "confident and optimistic", "juniper": "open and upbeat", "maple": "cheerful and candid",
                 "sol": "savvy and relaxed", "spruce": "calm and affirming", "vale": "bright and inquisitive"},
    "realtime": {"alloy": "neutral and balanced", "ash": "clear and direct", "ballad": "soft and expressive",
                 "cedar": "deep and grounded", "coral": "warm and bright", "echo": "smooth and even",
                 "marin": "natural and warm", "sage": "calm and measured", "shimmer": "light and bright",
                 "verse": "lively and expressive"},
    "grok": {"ara": "warm and friendly", "eve": "energetic and bright", "leo": "authoritative",
             "rex": "confident and deep", "sal": "smooth and calm"},
}
DEFAULTS = {"gpt-live": "sol", "realtime": "marin", "grok": "eve"}
# "a deeper voice" -> one pick per engine. gpt-live pitch measured 11-28 on the cached preview WAVs (median F0):
# arbor 120, spruce 129, ember 135, cove 144, breeze 152, juniper 192, maple 223, sol 229, vale 240 Hz. Other
# engines follow the vendors' descriptions. The receipt names the voice and offers a preview.
DESCRIBED = {
    "deeper": ("arbor", "cedar", "rex"), "lower": ("arbor", "cedar", "rex"),
    "higher": ("vale", "shimmer", "ara"), "brighter": ("vale", "shimmer", "eve"), "lighter": ("vale", "shimmer", "ara"),
    "warmer": ("ember", "coral", "ara"), "softer": ("spruce", "ballad", "sal"), "calmer": ("spruce", "sage", "sal"),
    "more energetic": ("juniper", "verse", "eve"), "more upbeat": ("juniper", "verse", "eve"),
    "more direct": ("cove", "ash", "rex"), "more relaxed": ("sol", "marin", "sal"),
    "male": ("cove", "cedar", "rex"), "female": ("sol", "marin", "eve"),
    "man": ("cove", "cedar", "rex"), "woman": ("sol", "marin", "eve"),
    "guy": ("cove", "cedar", "rex"), "dude": ("cove", "cedar", "rex"), "masculine": ("cove", "cedar", "rex"),
    "girl": ("sol", "marin", "eve"), "lady": ("sol", "marin", "eve"), "feminine": ("sol", "marin", "eve"),
}
# "Yeah, man, ..." is not a voice request: these count only right before "voice" ("a guy's voice", "a male voice").
GENDER = {"male", "female", "man", "woman", "guy", "dude", "masculine", "girl", "lady", "feminine"}
MAX_WORDS = 25  # spoken preference commands are short; a long turn that mentions voice is conversation
ENGINES = ("gpt-live", "realtime", "grok")
SPEEDS = {-2: "much slower", -1: "a little slower", 0: "", 1: "a little faster", 2: "much faster"}
REALTIME_SPEED = {-2: 0.8, -1: 0.9, 0: 1.0, 1: 1.12, 2: 1.25}  # gpt-realtime audio.output.speed (0.25-1.5)
MAX_RULES = 8
RULE_CHARS = 120
NOTE_CHARS = 600  # the persona note never grows past this: no context rot
LENGTHS = {"concise": "keep answers short: one or two sentences unless Kevin asks for more",
           "thorough": "give fuller answers with the important details when it helps"}
STYLES = ("casual", "formal", "warmer", "calmer", "more energetic", "more natural",
          "less robotic", "friendlier", "more serious", "playful", "quieter", "louder")

_NAMES = sorted({n for v in VOICES.values() for n in v}, key=len, reverse=True)
_NAME = r"\b(?P<name>" + "|".join(_NAMES) + r")\b"
_DESC = r"\b(?P<desc>" + "|".join(sorted(map(re.escape, DESCRIBED), key=len, reverse=True)) + r")\b"

# Anything about lanes, tiers or other bots is not a voice preference ("drop the sol lanes", "ask pc ...").
NOT_VOICE = re.compile(r"\b(lanes?|tiers?|preset|council|@\w+|ask\s+(?:the\s+)?\w+\s+bot)\b", re.I)
VOICE_WORD = re.compile(r"\b(voice|sound|accent|tone)\b", re.I)
CHANGE = re.compile(r"\b(change|switch|swap|set|use|try|pick|make|give\s+me|go\s+with|want|prefer|can\s+you\s+(?:get|have)"
                    r"|i'?d\s+like|let'?s\s+(?:do|try|use|go\s+with))\b", re.I)
PREVIEW = re.compile(r"\b(preview|let\s+me\s+hear|play|demo|audition|sample\s+of)\b|\bwhat\s+(?:does|do|would)\b.{0,40}"
                     r"\bsound(?:s)?\s+like\b|\bhow\s+(?:does|do|would)\b.{0,40}\bsound\b", re.I)
SPEED = re.compile(r"\b(?:(?:talk|talking|speak|speaking|go|say\s+it|read)\s+(?:a\s+(?:little|bit|lot)\s+|much\s+|way\s+)?(?:bit\s+)?"
                   r"(?P<dir>faster|quicker|slower|more\s+slowly|more\s+quickly)|(?P<verb>slow|speed)\s+(?:it\s+)?"
                   r"(?P<updown>down|up)(?:\s+(?:your|the|a\s+bit|a\s+little)?\s*(?:talking|speech|speaking|pace|voice))?"
                   r"|(?P<normal>normal|regular|usual)\s+(?:speed|pace))\b", re.I)
STYLE = re.compile(r"\b(?:sound|be|talk|speak|keep\s+it)\b.{0,20}?\b(?P<style>" + "|".join(map(re.escape, STYLES)) + r")\b", re.I)
_CLIP_FILE = (r"(?:(?:the|this|that|my) )?(?:clip|sample|(?:voice )?recording|voice memo|voice note|audio file)"
              r"(?: (?:i (?:just )?(?:sent|uploaded|shared)|i've (?:sent|uploaded|shared)))?")
CLIP = re.compile(r"(?:hey[, ]+)?(?:(?:can|could|would) you )?(?:please )?(?:"
                  r"(?:use|try|switch to|go with) (?:" + _CLIP_FILE + r"|my voice)"
                  r"(?: (?:as|for) your voice| to sound like me)?"
                  r"|(?:clone|copy) my voice(?: (?:from|using) " + _CLIP_FILE + r")?"
                  r"|sound like (?:me|my voice|" + _CLIP_FILE + r"))"
                  r"(?:,? please)?[.!?]*", re.I)
CLIP_REF = re.compile(r"\b(?:the|this|that|my|a)\s+(?:clip|(?:voice\s+)?recording|voice\s+memo|voice\s+note|audio\s+file)\b"
                      r"|\b(?:clip|recording|sample|memo|file)\s+i\s+(?:just\s+)?(?:sent|uploaded|shared)\b", re.I)
RESET = re.compile(r"\b(?:reset|go\s+back\s+to|back\s+to|restore)\b.{0,30}\bvoice\b"
                   r"|\buse\b.{0,20}\b(?:default|normal|usual|original|old) voice\b", re.I)
NEGATED_CHANGE = re.compile(r"\b(?:don'?t|do not|never)\s+(?:change|switch|swap|set|use|try|reset|preview|talk|speak)\b", re.I)
QUERY = re.compile(r"\bwhat\s+voice\b|\bwhich\s+voice\b.{0,30}\b(?:using|on|is\s+this)\b|\bwhat\s+voices\b"
                   r"|\b(?:list|which|what)\b.{0,20}\bvoices?\b.{0,20}\b(?:available|options|can\s+you|do\s+you\s+have)\b", re.I)
# Kevin describing the feature, not using it: "let's say I want you to talk faster", "like if I say ...".
HYPOTHETICAL = re.compile(r"\b(?:let'?s\s+say|for\s+example|like\s+if|if\s+i\s+(?:say|want|ask|mention)|should\s+be\s+able"
                          r"|so\s+that|imagine|what\s+if|would\s+it|could\s+we\s+get|can\s+we\s+get|is\s+it\s+possible)\b", re.I)
# A standing length preference. "be concise", "talk less", "shorter answers" are one on their own; "say more about
# that" or "explain more" asks about this answer, so those count only with a standing marker (PERSIST).
LENGTH = re.compile(r"\b(?:(?P<less>talk\s+less|say\s+less|be\s+(?:more\s+)?(?:concise|brief|short(?:er)?)"
                    r"|shorter\s+answers|less\s+wordy|stop\s+rambling)"
                    r"|(?P<more>be\s+(?:more\s+)?(?:thorough|detailed)|longer\s+answers|fuller\s+answers))\b", re.I)
LENGTH_WEAK = re.compile(r"\b(?:(?P<less>keep\s+it\s+(?:short|brief)|less\s+detail|get\s+to\s+the\s+point|too\s+long)"
                         r"|(?P<more>talk\s+(?:a\s+lot\s+)?more|say\s+more|more\s+detail(?:s|ed)?|explain\s+more|talk\s+a\s+lot))\b"
                         r"(?!\s+(?:slower|faster|quicker|more\s+slowly|slowly|quickly))", re.I)
RULE = re.compile(r"\b(?P<neg>never|stop|quit|no\s+more|don'?t|do\s+not)\s+(?P<rule>(?:ever\s+)?"
                  r"(?:read(?:ing)?|say(?:ing)?|spell(?:ing)?|mention(?:ing)?|list(?:ing)?|repeat(?:ing)?|narrat\w*|"
                  r"tell(?:ing)?\s+me|call(?:ing)?\s+me|ask(?:ing)?\s+me|apologiz\w*|thank(?:ing)?\s+me)\b.{2,160})", re.I)
PERSIST = re.compile(r"\b(?:to\s+me|out\s+loud|aloud|anymore|any\s+more|ever|going\s+forward|from\s+now\s+on|in\s+the\s+future"
                     r"|useless|annoying|on\s+calls?|every\s+time|always|in\s+general|generally|by\s+default)\b", re.I)
STANDING = re.compile(r"\b(?:going\s+forward|from\s+now\s+on|in\s+the\s+future|always|in\s+general|generally|by\s+default"
                      r"|every\s+time|on\s+calls?|anymore)\b", re.I)
UNDO = re.compile(r"\b(?:undo|revert|take\s+back)\b.{0,25}\b(?:voice|voice\s+change|preference)\b"
                  r"|\bforget\b.{0,20}\b(?:voice\s+)?(?:rules?|preferences?)\b", re.I)
GENERIC = re.compile(r"\b(?:change|switch|swap|new|different|another)\b.{0,20}\bvoice\b"
                     r"|\bvoice\b.{0,12}\b(?:change|switch)\b", re.I)


def command(text: str) -> dict | None:
    """Kevin's words -> one voice-preference command, or None when the words are not about the voice.

    kinds: set (voice, speed, style, length, rule), preview, clip, reset, undo, query, choose (wants a change,
    named nothing). Hypotheticals ("let's say I want you to talk faster") are not commands.
    """
    if not isinstance(text, str) or len(text) > 300:
        return None
    t = " ".join(text.split()).replace("\u2019", "'")
    if not t or NOT_VOICE.search(t) or HYPOTHETICAL.search(t) or NEGATED_CHANGE.search(t) or len(t.split()) > MAX_WORDS:
        return None
    low = t.lower()
    if re.fullmatch(r"preview(?: it)?(?: please)?[.!?]?", low):
        return {"kind": "preview", "name": None, "desc": None, "pending": True}
    if UNDO.search(low):
        return {"kind": "undo"}
    # Intent first, before any generic verb (use/preview/play) or preset name (Cedar) can match. Exact shorthand is a
    # clip request; a turn that hands over a clip/recording for some other job ("... to preview the captions",
    # "... a video about Cedar trees") is an ordinary request, not a voice preference.
    if CLIP.fullmatch(low):
        return {"kind": "clip"}
    if CLIP_REF.search(low):
        return None
    name = re.search(_NAME, low)
    desc = re.search(_DESC, low)
    if desc and desc.group("desc") in GENDER and not re.match(r"(?:'s)?\s+(?:sounding\s+)?voice\b", low[desc.end():]):
        desc = None
    voiceish = bool(VOICE_WORD.search(low))
    if PREVIEW.search(low) and (name or desc or voiceish):
        if name or desc:
            return {"kind": "preview", "name": name.group("name") if name else None,
                    "desc": desc.group("desc") if desc else None}
        if re.search(r"\b(?:new|that|the)\s+voice\b|\bit\b", low):
            return {"kind": "preview", "name": None, "desc": None, "pending": True}
    if voiceish and QUERY.search(low):
        return {"kind": "query"}
    if RESET.search(low) and not name and not desc:
        return {"kind": "reset"}
    cmd: dict = {"kind": "set"}
    if name and (voiceish or CHANGE.search(low)) and not re.search(r"\b(?:sol|grok)\s+(?:lane|model|6)", low):
        # A bare voice name needs a change verb or the word voice: "use cove", "switch your voice to cedar".
        # "sol"/"ash"/"echo"/"sage" are also ordinary words; require "voice" for them unless a change verb is next to it.
        word = name.group("name")
        common = word in {"sol", "ash", "echo", "sage", "verse", "alloy", "coral", "rex", "leo", "eve", "sal", "ara"}
        if voiceish or not common or re.search(rf"\b(?:use|switch\s+to|try|go\s+with|pick)\s+{word}\b", low):
            cmd["name"] = word
    if desc and "name" not in cmd and (voiceish or re.search(r"\b(?:sound|be)\b", low)) and CHANGE.search(low) is not None:
        cmd["desc"] = desc.group("desc")
    elif desc and "name" not in cmd and voiceish:
        cmd["desc"] = desc.group("desc")
    sp = SPEED.search(low)
    if sp and sp.group("verb") and len(t.split()) > 6 and not re.search(r"\b(?:talk|speak|speech|pace|voice)", low):
        sp = None  # "spin up servers to speed up": only a short "slow down" or one about talking is about pace
    if sp:
        if sp.group("normal"):
            cmd["speed"] = "normal"
        else:
            faster = bool(re.search(r"faster|quicker|quickly", sp.group("dir") or "")) or (sp.group("updown") or "") == "up"
            big = bool(re.search(r"\b(?:a\s+lot|much|way)\b", low))
            cmd["speed"] = (2 if big else 1) * (1 if faster else -1)
    ln = LENGTH.search(low) or (STANDING.search(low) and LENGTH_WEAK.search(low))
    if ln:
        cmd["length"] = "concise" if ln.group("less") else "thorough"
    ru = RULE.search(t)
    if ru and (ru.group("neg").lower() in ("never", "stop", "quit", "no more") or PERSIST.search(ru.group("rule"))):
        rule = re.split(r"\b(?:because|since|cause|it's|that's)\b|[.;!?]", ru.group("rule"))[0].strip(" ,")
        neg = "never" if ru.group("neg").lower() == "never" else "don't"
        head, _, rest = rule.partition(" ")
        if head.lower().endswith("ing"):  # "stop saying on it" -> "don't say on it"
            base = {"apologizing": "apologize", "narrating": "narrate"}.get(head.lower(), head[:-3])
            rule = (base + " " + rest).strip()
        if len(rule.split()) >= 2:
            cmd["rule"] = f"{neg} {rule}"[:RULE_CHARS]
    st = STYLE.search(low)
    if st and not (desc and st.group("style") == desc.group("desc") and "desc" in cmd):
        cmd["style"] = st.group("style")
    if len(cmd) > 1:
        return cmd
    if voiceish and GENERIC.search(low):
        return {"kind": "choose"}
    return None


# ------------------------------------------------------------------------------------------------ storage
def load(path: Path | None = None) -> dict:
    path = Path(path or os.environ.get("Z0LIVE_VOICES_FILE") or FILE)
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def primary(path: Path | None = None) -> dict:
    return as_dict(load(path).get("primary"))


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def list_value(value) -> list:
    return value if isinstance(value, list) else []


def voice(engine: str, path: Path | None = None) -> str:
    """The voice the next session on this engine starts with (validated; the default when unset or invalid)."""
    chosen = as_dict(primary(path).get("voices")).get(engine)
    return chosen if isinstance(chosen, str) and chosen in VOICES.get(engine, {}) else DEFAULTS.get(engine, "")


def speed_level(path: Path | None = None) -> int:
    return _speed(primary(path))


def _speed(pref: dict) -> int:
    level = pref.get("speed", 0)
    return level if type(level) is int and level in SPEEDS else 0


def realtime_speed(path: Path | None = None) -> float:
    return REALTIME_SPEED[speed_level(path)]


def persona_note(path: Path | None = None) -> str:
    """Delivery preferences for the persona; empty when Kevin set none."""
    pref = primary(path)
    parts = []
    if SPEEDS[_speed(pref)]:
        parts.append(f"speak {SPEEDS[_speed(pref)]} than your default pace")
    styles = [s for s in list_value(pref.get("style")) if s in STYLES][-3:]
    if styles:
        parts.append("sound " + ", ".join(styles))
    length = pref.get("length")
    if isinstance(length, str) and length in LENGTHS:
        parts.append(LENGTHS[length])
    parts += [r for r in list_value(pref.get("rules")) if isinstance(r, str)][-MAX_RULES:][::-1]
    if not parts:
        return ""
    return ("Kevin's standing voice preferences (he set these by voice; follow them): " + "; ".join(parts) + ".")[:NOTE_CHARS]


def _atomic_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def save(update, *, path: Path | None = None, now: float | None = None) -> dict:
    """Serialize writers, back up the exact previous bytes, then atomically replace the config."""
    path = Path(path or os.environ.get("Z0LIVE_VOICES_FILE") or FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = load(path)
        new = update(old)
        if new is None:
            return old
        if path.exists():
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() if now is None else now))
            seqs = (p.name.rsplit("-", 2)[1] for p in path.parent.glob(f"{path.name}.bak-{stamp}-[0-9]*-prefs"))
            seq = max((int(s) for s in seqs if s.isdecimal()), default=-1) + 1
            backup = path.with_name(f"{path.name}.bak-{stamp}-{seq:06d}-prefs")
            _atomic_write(backup, path.read_bytes())
        _atomic_write(path, (json.dumps(new, indent=1) + "\n").encode())
        backups = sorted(path.parent.glob(path.name + ".bak-*-prefs"))
        for stale in backups[:-KEEP_BACKUPS]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass  # retention must not turn a successful save into a failure receipt
    return new


def set_guest(guest: str, path: Path | None = None) -> dict:
    """The plugin's guest switch, as a merge (it used to overwrite the whole file, dropping the primary voice)."""
    def update(doc):
        doc["guest"] = guest
        return doc
    return save(update, path=path)


# ------------------------------------------------------------------------------------------------ apply
def pick(cmd: dict, engine: str) -> str | None:
    """The concrete voice a set/preview command means on this engine (None: nothing named for it)."""
    name = cmd.get("name")
    if name:
        if name in VOICES[engine]:
            return name
        return None
    desc = cmd.get("desc")
    if desc:
        return DESCRIBED[desc][ENGINES.index(engine)]
    return None


def _say_voice(engine: str, name: str) -> str:
    return f"{name.capitalize()}, {VOICES[engine][name]}"


def options(engine: str) -> str:
    names = [n.capitalize() for n in VOICES[engine]]
    return ", ".join(names[:-1]) + " or " + names[-1]


def apply(text: str, engine: str = "gpt-live", *, by: str = "voice", path: Path | None = None,
          now: float | None = None, cmd: dict | None = None) -> dict | None:
    """Run one spoken voice-preference request. None when the words are not about the voice.

    Returns {ok, kind, say, ...}; `say` is the one-line receipt to speak. `preview` (engine, voice, sentence) is
    set when the caller should play a sample. Writes only for set/reset/clip; query/choose/preview are reads.
    """
    cmd = cmd or command(text)
    if not cmd:
        return None
    engine = engine if engine in VOICES else "gpt-live"
    current = voice(engine, path)
    kind = cmd["kind"]
    if kind == "query":
        note = persona_note(path)
        return {"ok": True, "kind": kind, "voice": current,
                "say": f"Next call uses {current.capitalize()}. Available voices: {options(engine)}."
                       + (f" {note.split(': ', 1)[1].capitalize()}" if note else "")}
    if kind == "choose":
        return {"ok": True, "kind": kind, "voice": current,
                "say": f"Sure. Pick one: {options(engine)}. Or say deeper, brighter, calmer or warmer."}
    if kind == "preview":
        target = current if cmd.get("pending") else pick(cmd, engine)
        if not target:
            return {"ok": False, "kind": kind, "error": "unknown voice for engine",
                    "say": f"{(cmd.get('name') or 'That').capitalize()} isn't a voice on this engine. Try {options(engine)}."}
        return {"ok": True, "kind": kind, "voice": target,
                "preview": {"engine": engine, "voice": target, "sentence": preview_sentence(target)},
                "say": f"Here's {target.capitalize()}."}
    stamp = now or time.time()
    said = text

    def record(doc, changed):
        pref = as_dict(doc.get("primary"))
        doc["primary"] = pref
        history = list_value(pref.get("history"))
        pref["history"] = (history + [{"at": stamp, "said": said, "by": by, "changed": changed}])[-HISTORY:]
        pref["updated"] = stamp
        return pref

    if kind == "clip":
        def set_clip(doc):
            pref = record(doc, {"clip": "requested"})
            pref["clip"] = {"requested": said, "at": stamp, "status": "pending: no voice-cloning engine wired"}
            return doc
        save(set_clip, path=path, now=stamp)
        return {"ok": False, "kind": kind, "voice": current, "saved": True,
                "say": (f"I saved that you want the voice from your clip. Cloning isn't wired into calls yet, so calls "
                        f"stay on {current.capitalize()} until it is.")}

    if kind == "undo":
        target = Path(path or os.environ.get("Z0LIVE_VOICES_FILE") or FILE)
        restored = None

        def restore_prior(doc):
            nonlocal restored
            current_pref = as_dict(doc.get("primary"))
            for path_ in sorted(target.parent.glob(target.name + ".bak-*-prefs"), reverse=True):
                before = primary(path_)
                if before != current_pref:
                    restored = before
                    doc["primary"] = before
                    record(doc, {"undo": True})
                    return doc
            return None
        save(restore_prior, path=target, now=stamp)
        if restored is None:
            return {"ok": False, "kind": kind, "voice": current, "say": "There's no earlier voice setting to go back to."}
        back = voice(engine, path)
        return {"ok": True, "kind": kind, "voice": back, "say": f"Undone. Next call uses {back.capitalize()}."}

    if kind == "reset":
        def reset(doc):
            pref = record(doc, {"reset": True})
            pref.pop("voices", None)
            pref.pop("speed", None)
            pref.pop("style", None)
            pref.pop("length", None)
            pref.pop("rules", None)
            return doc
        save(reset, path=path, now=stamp)
        return {"ok": True, "kind": kind, "voice": DEFAULTS[engine],
                "say": f"Back to normal. Next call uses {DEFAULTS[engine].capitalize()} at the usual pace."}

    # kind == set
    changed: dict = {}
    voices: dict = {}
    if cmd.get("name") or cmd.get("desc"):
        for eng in ENGINES:
            chosen = pick(cmd, eng)
            if chosen:
                voices[eng] = chosen
        if engine not in voices:
            return {"ok": False, "kind": kind, "error": "unknown voice for engine",
                    "say": f"{str(cmd.get('name')).capitalize()} isn't a voice on this engine. Try {options(engine)}."}
        changed["voices"] = voices

    if "style" in cmd:
        changed["style"] = cmd["style"]
    if "length" in cmd:
        changed["length"] = cmd["length"]
    if "rule" in cmd:
        changed["rule"] = cmd["rule"]

    def update(doc):
        if "speed" in cmd:
            level = _speed(as_dict(doc.get("primary")))
            changed["speed"] = 0 if cmd["speed"] == "normal" else max(-2, min(2, level + cmd["speed"]))
        pref = record(doc, changed)
        if voices:
            pref["voices"] = {**as_dict(pref.get("voices")), **voices}
        if "speed" in changed:
            if changed["speed"]:
                pref["speed"] = changed["speed"]
            else:
                pref.pop("speed", None)
        if "style" in changed:
            styles = [s for s in list_value(pref.get("style")) if s in STYLES and s != changed["style"]]
            pref["style"] = (styles + [changed["style"]])[-3:]
        if "length" in changed:
            pref["length"] = changed["length"]
        if "rule" in changed:
            key = re.sub(r"\W+", " ", changed["rule"].lower()).strip()
            rules = [r for r in list_value(pref.get("rules"))
                     if isinstance(r, str) and re.sub(r"\W+", " ", r.lower()).strip() != key]
            pref["rules"] = (rules + [changed["rule"]])[-MAX_RULES:]

        return doc
    save(update, path=path, now=stamp)

    parts = []
    if voices:
        parts.append(f"Next call uses {_say_voice(engine, voices[engine])}.")
    if "speed" in changed:
        level = changed["speed"]
        parts.append("Saved my usual pace for next call." if not level else f"Next call I'll talk {SPEEDS[level]}.")
    if "style" in changed:
        parts.append(f"Next call I'll sound {changed['style']}.")
    if "length" in changed:
        parts.append("Saved shorter answers for next call." if changed["length"] == "concise"
                     else "Saved fuller answers for next call.")
    if "rule" in changed:
        parts.append(f"Saved: {changed['rule']}.")
    guest = load(path).get("guest")
    if voices and isinstance(guest, dict) and guest.get("voice") == voices.get("gpt-live") and engine == "gpt-live":
        parts.append(f"Heads up: your guest also uses {voices['gpt-live'].capitalize()}.")
    if voices and engine == "gpt-live":
        parts.append("Want to hear it? Say preview.")
    # Speed, style, length and rules can start now as a note to the live session; a new voice cannot (next call).
    now_note = persona_note(path) if any(k in changed for k in ("speed", "style", "length", "rule")) else ""
    return {"ok": True, "kind": kind, "voice": voices.get(engine, current), "changed": changed, "say": " ".join(parts),
            **({"note": now_note} if now_note else {})}


def preview_sentence(name: str) -> str:
    return f"Hi Kevin, this is {name.capitalize()}, and this is how I sound on a call."


def preview_file(engine: str, name: str) -> Path:
    directory = Path(os.environ.get("Z0LIVE_VOICE_PREVIEWS") or PREVIEW_DIR)
    return directory / f"{engine}-{name}-v2.wav"
