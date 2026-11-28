"""Voice preferences from conversation: "switch to a deeper voice", "talk faster", "use the clip I sent".

One shared file (~/.config/z0live/voices.json, the same file that holds the guest voice) keeps the primary
voice per engine plus speed and style. Realtime sessions cannot swap voice mid-session, so a change applies
from the next call; speed and style go into that call's persona. Kevin's words are kept verbatim in a short
history. Every write backs the old file up first and merges, so the guest key (and anything else) survives.

Stdlib only: imported by mobile_live (phone path), grok_leg, the Hermes plugin and desktop core.py by path.
"""
from __future__ import annotations

import json
import os
import re
import shutil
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
# "a deeper voice" -> one pick per engine. Heuristic by the vendors' own descriptions; the receipt names the
# voice and offers a preview, so a wrong guess costs one sentence.
DESCRIBED = {
    "deeper": ("cove", "cedar", "rex"), "lower": ("cove", "cedar", "rex"),
    "higher": ("vale", "shimmer", "ara"), "brighter": ("vale", "shimmer", "eve"), "lighter": ("vale", "shimmer", "ara"),
    "warmer": ("arbor", "coral", "ara"), "softer": ("spruce", "ballad", "sal"), "calmer": ("spruce", "sage", "sal"),
    "more energetic": ("juniper", "verse", "eve"), "more upbeat": ("juniper", "verse", "eve"),
    "more direct": ("cove", "ash", "rex"), "more relaxed": ("sol", "marin", "sal"),
    "male": ("cove", "cedar", "rex"), "female": ("sol", "marin", "eve"),
    "man": ("cove", "cedar", "rex"), "woman": ("sol", "marin", "eve"),
}
ENGINES = ("gpt-live", "realtime", "grok")
SPEEDS = {-2: "much slower", -1: "a little slower", 0: "", 1: "a little faster", 2: "much faster"}
REALTIME_SPEED = {-2: 0.8, -1: 0.9, 0: 1.0, 1: 1.12, 2: 1.25}  # gpt-realtime audio.output.speed (0.25-1.5)
STYLES = ("casual", "formal", "concise", "brief", "warmer", "calmer", "more energetic", "more natural",
          "less robotic", "friendlier", "more serious", "playful", "quieter", "louder")

_NAMES = sorted({n for v in VOICES.values() for n in v}, key=len, reverse=True)
_NAME = r"\b(?P<name>" + "|".join(_NAMES) + r")\b"
_DESC = r"\b(?P<desc>" + "|".join(sorted(map(re.escape, DESCRIBED), key=len, reverse=True)) + r")\b"
_YOUR = r"(?:your|the|a|an|that|this|my|z0live'?s?|hermes'?s?)?"
# Anything about lanes, tiers or other bots is not a voice preference ("drop the sol lanes", "ask pc ...").
NOT_VOICE = re.compile(r"\b(lanes?|tiers?|preset|council|@\w+|ask\s+(?:the\s+)?\w+\s+bot)\b", re.I)
VOICE_WORD = re.compile(r"\b(voice|sound|accent|tone)\b", re.I)
CHANGE = re.compile(r"\b(change|switch|swap|set|use|try|pick|make|give\s+me|go\s+with|want|prefer|can\s+you\s+(?:get|have)"
                    r"|i'?d\s+like|let'?s\s+(?:do|try|use|go\s+with))\b", re.I)
PREVIEW = re.compile(r"\b(preview|let\s+me\s+hear|play|demo|audition|sample\s+of)\b|\bwhat\s+(?:does|do|would)\b.{0,40}"
                     r"\bsound(?:s)?\s+like\b|\bhow\s+(?:does|do|would)\b.{0,40}\bsound\b", re.I)
SPEED = re.compile(r"\b(?:(?:talk|speak|go|say\s+it|read)\w*\s+(?:a\s+(?:little|bit|lot)\s+|much\s+|way\s+)?(?:bit\s+)?"
                   r"(?P<dir>faster|quicker|slower|more\s+slowly|more\s+quickly)|(?P<verb>slow|speed)\s+(?:it\s+)?"
                   r"(?P<updown>down|up)(?:\s+(?:your|the|a\s+bit|a\s+little)?\s*(?:talking|speech|speaking|pace|voice))?"
                   r"|(?P<normal>normal|regular|usual)\s+(?:speed|pace))\b", re.I)
STYLE = re.compile(r"\b(?:sound|be|talk|speak|keep\s+it)\b.{0,20}?\b(?P<style>" + "|".join(map(re.escape, STYLES)) + r")\b", re.I)
CLIP = re.compile(r"\b(clip|sample|recording|voice\s*memo|voice\s*note|audio\s+file|my\s+voice|clone|cloning|sound\s+like\s+me)\b",
                  re.I)
RESET = re.compile(r"\b(?:reset|go\s+back\s+to|back\s+to|restore|default)\b.{0,30}\b(?:voice|normal|default|usual|original)\b"
                   r"|\b(?:normal|default|usual|original|old)\s+voice\b", re.I)
QUERY = re.compile(r"\bwhat\s+voice\b|\bwhich\s+voice\b.{0,30}\b(?:using|on|is\s+this)\b|\bwhat\s+voices\b"
                   r"|\b(?:list|which|what)\b.{0,20}\bvoices?\b.{0,20}\b(?:available|options|can\s+you|do\s+you\s+have)\b", re.I)
GENERIC = re.compile(r"\b(?:change|switch|swap|new|different|another)\b.{0,20}\bvoice\b"
                     r"|\bvoice\b.{0,12}\b(?:change|switch)\b", re.I)


def command(text: str) -> dict | None:
    """Kevin's words -> one voice-preference command, or None when the words are not about the voice.

    kinds: set (voice and/or speed/style), preview, clip, reset, query, choose (wants a change, named nothing).
    """
    t = " ".join(str(text or "").split())[:500]
    if not t or NOT_VOICE.search(t):
        return None
    low = t.lower()
    name = re.search(_NAME, low)
    desc = re.search(_DESC, low)
    voiceish = bool(VOICE_WORD.search(low))
    if PREVIEW.search(low) and (name or desc or voiceish):
        if name or desc:
            return {"kind": "preview", "name": name.group("name") if name else None,
                    "desc": desc.group("desc") if desc else None}
        if re.search(r"\b(?:new|that|the)\s+voice\b|\bit\b", low):
            return {"kind": "preview", "name": None, "desc": None, "pending": True}
    if CLIP.search(low) and (CHANGE.search(low) or voiceish or "sound like" in low):
        if not re.search(r"\b(?:record(?:ing)?\s+(?:the|this)\s+call|call\s+recording)\b", low):
            return {"kind": "clip"}
    if voiceish and QUERY.search(low):
        return {"kind": "query"}
    if RESET.search(low) and (voiceish or SPEED.search(low)):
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
    if sp:
        if sp.group("normal"):
            cmd["speed"] = "normal"
        else:
            faster = bool(re.search(r"faster|quicker|quickly", sp.group("dir") or "")) or (sp.group("updown") or "") == "up"
            big = bool(re.search(r"\b(?:a\s+lot|much|way)\b", low))
            cmd["speed"] = (2 if big else 1) * (1 if faster else -1)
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
    value = load(path).get("primary")
    return value if isinstance(value, dict) else {}


def voice(engine: str, path: Path | None = None) -> str:
    """The voice the next session on this engine starts with (validated; the default when unset or invalid)."""
    chosen = (primary(path).get("voices") or {}).get(engine)
    return chosen if isinstance(chosen, str) and chosen in VOICES.get(engine, {}) else DEFAULTS.get(engine, "")


def speed_level(path: Path | None = None) -> int:
    level = primary(path).get("speed", 0)
    return level if isinstance(level, int) and level in SPEEDS else 0


def realtime_speed(path: Path | None = None) -> float:
    return REALTIME_SPEED[speed_level(path)]


def persona_note(path: Path | None = None) -> str:
    """Delivery preferences for the persona; empty when Kevin set none."""
    pref = primary(path)
    parts = []
    if SPEEDS[speed_level(path)]:
        parts.append(f"speak {SPEEDS[speed_level(path)]} than your default pace")
    styles = [s for s in pref.get("style") or [] if isinstance(s, str) and s in STYLES][-3:]
    if styles:
        parts.append("sound " + ", ".join(styles))
    if not parts:
        return ""
    return "Kevin's voice preferences for this call: " + "; ".join(parts) + "."


def save(update, *, path: Path | None = None, now: float | None = None) -> dict:
    """Back up voices.json, then merge `update(old) -> new` and write atomically. Returns the new document."""
    path = Path(path or os.environ.get("Z0LIVE_VOICES_FILE") or FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = load(path)
    new = update(json.loads(json.dumps(old)))
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now or time.time()))
        backup = path.with_name(f"{path.name}.bak-{stamp}-prefs")
        if not backup.exists():
            shutil.copy2(path, backup)
        backups = sorted(path.parent.glob(path.name + ".bak-*-prefs"))
        for stale in backups[:-KEEP_BACKUPS]:
            stale.unlink(missing_ok=True)
    tmp = path.with_suffix(".tmp-prefs")
    tmp.write_text(json.dumps(new, indent=1) + "\n")
    tmp.replace(path)  # atomic: the adapter reads this file at every call start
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
                "say": f"I'm on {current.capitalize()}. Other voices: {options(engine)}."
                       + (f" {note.split(': ', 1)[1].capitalize()}" if note else "")}
    if kind == "choose":
        return {"ok": True, "kind": kind, "voice": current,
                "say": f"Sure. Pick one: {options(engine)}. Or say deeper, brighter, calmer or warmer."}
    if kind == "preview":
        target = pick(cmd, engine) if not cmd.get("pending") else ((primary(path).get("voices") or {}).get(engine) or current)
        if not target:
            return {"ok": False, "kind": kind, "error": "unknown voice for engine",
                    "say": f"{(cmd.get('name') or 'That').capitalize()} isn't a voice on this engine. Try {options(engine)}."}
        return {"ok": True, "kind": kind, "voice": target,
                "preview": {"engine": engine, "voice": target, "sentence": preview_sentence(target)},
                "say": f"Here's {target.capitalize()}."}
    stamp = now or time.time()
    said = " ".join(str(text or "").split())[:300]

    if kind == "clip":
        def update(doc):
            pref = doc.setdefault("primary", {})
            pref["clip"] = {"requested": said, "at": stamp, "status": "pending: no voice-cloning engine wired"}
            pref.setdefault("history", []).append({"at": stamp, "said": said, "by": by, "changed": {"clip": "requested"}})
            pref["history"] = pref["history"][-HISTORY:]
            pref["updated"] = stamp
            return doc
        save(update, path=path, now=stamp)
        return {"ok": False, "kind": kind, "voice": current, "saved": True,
                "say": (f"I saved that you want the voice from your clip. Cloning isn't wired into calls yet, so calls "
                        f"stay on {current.capitalize()} until it is.")}

    if kind == "reset":
        def update(doc):
            pref = doc.setdefault("primary", {})
            pref.pop("voices", None)
            pref.pop("speed", None)
            pref.pop("style", None)
            pref.setdefault("history", []).append({"at": stamp, "said": said, "by": by, "changed": {"reset": True}})
            pref["history"] = pref["history"][-HISTORY:]
            pref["updated"] = stamp
            return doc
        save(update, path=path, now=stamp)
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
    level = speed_level(path)
    if "speed" in cmd:
        level = 0 if cmd["speed"] == "normal" else max(-2, min(2, level + cmd["speed"]))
        changed["speed"] = level
    if "style" in cmd:
        changed["style"] = cmd["style"]

    def update(doc):
        pref = doc.setdefault("primary", {})
        if voices:
            pref["voices"] = {**(pref.get("voices") if isinstance(pref.get("voices"), dict) else {}), **voices}
        if "speed" in changed:
            if level:
                pref["speed"] = level
            else:
                pref.pop("speed", None)
        if "style" in changed:
            styles = [s for s in pref.get("style") or [] if s != changed["style"]]
            pref["style"] = (styles + [changed["style"]])[-3:]
        pref.setdefault("history", []).append({"at": stamp, "said": said, "by": by, "changed": changed})
        pref["history"] = pref["history"][-HISTORY:]
        pref["updated"] = stamp
        return doc
    save(update, path=path, now=stamp)

    parts = []
    if voices:
        parts.append(f"Next call uses {_say_voice(engine, voices[engine])}.")
    if "speed" in changed:
        parts.append("Next call I'll talk at the usual pace." if not level else f"Next call I'll talk {SPEEDS[level]}.")
    if "style" in changed:
        parts.append(f"Next call I'll sound {changed['style']}.")
    guest = load(path).get("guest")
    if voices and isinstance(guest, dict) and guest.get("voice") == voices.get("gpt-live") and engine == "gpt-live":
        parts.append(f"Heads up: your guest also uses {voices['gpt-live'].capitalize()}.")
    if voices:
        parts.append("Want to hear it? Say preview.")
    return {"ok": True, "kind": kind, "voice": voices.get(engine, current), "changed": changed, "say": " ".join(parts)}


def preview_sentence(name: str) -> str:
    return f"Hi Kevin, this is {name.capitalize()}. If you like how I sound, I'll be your voice from the next call."


def preview_file(engine: str, name: str) -> Path:
    return PREVIEW_DIR / f"{engine}-{name}.wav"
