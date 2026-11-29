"""Owner voice preferences on broker-owned Frameless Bidi calls (next call only).

Frameless Bidi has no function tools, so the model cannot call a setter. Its delegation text is the
model's paraphrase and is never trusted for a write. The only words that can change a preference are
the provider's finalized user transcript (`turn.done`, role user) for the same user turn the delegation
names (`user_bidi_turn_id`), on this call, while that turn is still the latest owner turn.

Supported here: a GPT-Live preset (named or described), pace, style, reset, "which voice", "pick one",
and a one-sentence preview. Everything else the shared store knows (clips, delivery rules, answer
length, undo) is declined on this transport without a write. Nothing changes the current call: the
voice, pace and style apply when the next Bidi call is signaled (live.voice / next_call_note).

Scope: these settings live under their own top-level `bidi` key of the shared voices.json. Bidi reads
and writes only that key, so a desktop/Realtime change never alters a phone call and a phone change or
reset never touches desktop voices, pace, style, length or rules (`primary`). Every receipt names only
the next GPT-Live phone call, and that is all it changes.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path

LOG = logging.getLogger("z0live.bidi_voice")

ENGINE = "gpt-live"
SCOPE = "bidi"  # top-level key in voices.json; never `primary` (desktop/Realtime and the adapter path)
NEXT_CALL = "next GPT-Live phone call"
ON_NEXT = "On the " + NEXT_CALL + ","
# How long a voice-like delegation waits for its finalized user turn, and how long a finalized voice
# command waits for the model's delegation before the broker speaks the receipt on its own.
TRANSCRIPT_WAIT_S = 2.5
DELEGATION_GRACE_S = 1.5
TURN_MAX_AGE_S = 30.0
PREVIEW_CAPABILITY = "voice_preview"
HISTORY = 20
# Gate only: which delegations are worth holding for their transcript. Never a reason to write.
VOICE_WORDS = re.compile(
    r"\b(voices?|pace|speed|faster|slower|quicker|slow down|speed up|casual|formal|preview|let me hear)\b",
    re.I,
)

NOT_CONFIRMED = "I couldn't confirm what you said, so no voice setting changed."
NOT_OWNER = "Only Kevin's paired phone can change my voice. Nothing changed."
SAVE_FAILED = "I couldn't save that voice setting. Nothing changed."
UNSUPPORTED = "Phone calls can change my voice, pace or style. That setting isn't supported here, so nothing changed."


def prefs():
    """voice-adapter/voice_prefs.py, shared with the desktop Realtime path (helpers and locked save only)."""
    from .core import _voice_prefs

    return _voice_prefs()


def scoped(path: Path | None = None) -> dict:
    """The Bidi-only settings: {voice, speed, style, history, updated}. Never reads `primary`."""
    p = prefs()
    return p.as_dict(p.load(path).get(SCOPE))


def default_voice() -> str:
    """The deployment default when nothing is saved for phone calls: Z0LIVE_LIVE_VOICE, else Sol."""
    from . import bidi_protocol as bp

    value = os.environ.get("Z0LIVE_LIVE_VOICE", bp.DEFAULT_VOICE)
    return value if value in bp.VOICES else bp.DEFAULT_VOICE


def saved_voice(path: Path | None = None) -> str | None:
    """The GPT-Live preset Kevin explicitly saved for phone calls, or None (the deployment default applies)."""
    try:
        chosen = scoped(path).get("voice")
        return chosen if isinstance(chosen, str) and chosen in prefs().VOICES[ENGINE] else None
    except Exception:  # a broken preference file must never block a call
        return None


def _delivery(p, pref: dict) -> list[str]:
    parts = []
    level = p._speed(pref)
    if p.SPEEDS[level]:
        parts.append(f"speak {p.SPEEDS[level]} than your default pace")
    styles = [s for s in p.list_value(pref.get("style")) if s in p.STYLES][-3:]
    if styles:
        parts.append("sound " + ", ".join(styles))
    return parts


def next_call_note(path: Path | None = None) -> str:
    """Pace and style saved for phone calls, for the Bidi persona. Desktop delivery settings never apply."""
    try:
        p = prefs()
        parts = _delivery(p, scoped(path))
    except Exception:
        return ""
    if not parts:
        return ""
    return "- Kevin's standing voice preferences (he set these by voice; follow them): " + "; ".join(parts) + "."


def apply(transcript: str, cmd: dict, *, path: Path | None = None, offer_preview: bool = False,
          now: float | None = None) -> dict:
    """Run one supported Bidi command (set voice/speed/style, reset, query, choose). Writes only `bidi`.

    Returns {ok, kind, say, voice, changed?}. The caller has already checked owner, binding and support.
    """
    p = prefs()
    kind = cmd["kind"]
    current = saved_voice(path) or default_voice()
    if kind == "query":
        parts = [f"{ON_NEXT} I'll use {current.capitalize()}. Available voices: {p.options(ENGINE)}."]
        delivery = _delivery(p, scoped(path))
        if delivery:
            parts.append("Saved for phone calls: " + "; ".join(delivery) + ".")
        return {"ok": True, "kind": kind, "voice": current, "say": " ".join(parts)}
    if kind == "choose":
        return {"ok": True, "kind": kind, "voice": current,
                "say": f"Sure. Pick one: {p.options(ENGINE)}. Or say deeper, brighter, calmer or warmer."}
    stamp = now or time.time()

    def record(doc, changed):
        pref = p.as_dict(doc.get(SCOPE))
        doc[SCOPE] = pref
        history = p.list_value(pref.get("history"))
        pref["history"] = (history + [{"at": stamp, "said": transcript, "by": "bidi", "changed": changed}])[-HISTORY:]
        pref["updated"] = stamp
        return pref

    if kind == "reset":
        def reset(doc):
            pref = record(doc, {"reset": True})
            for key in ("voice", "speed", "style"):
                pref.pop(key, None)
            return doc
        p.save(reset, path=path, now=stamp)
        back = default_voice()
        return {"ok": True, "kind": kind, "voice": back, "changed": {"reset": True},
                "say": f"Back to normal. {ON_NEXT} I'll use {back.capitalize()} at the usual pace and style. "
                       "Desktop voice settings didn't change."}

    if kind != "set":
        return {"ok": False, "kind": kind, "say": UNSUPPORTED}
    changed: dict = {}
    if cmd.get("name") or cmd.get("desc"):
        chosen = p.pick(cmd, ENGINE)  # this engine only: never fan out to Realtime or Grok picks
        if not chosen:
            return {"ok": False, "kind": kind, "error": "unknown voice for engine",
                    "say": f"{str(cmd.get('name') or 'That').capitalize()} isn't a phone call voice. "
                           f"Try {p.options(ENGINE)}."}
        changed["voice"] = chosen
    if "style" in cmd:
        changed["style"] = cmd["style"]

    def update(doc):
        if "speed" in cmd:
            level = p._speed(p.as_dict(doc.get(SCOPE)))
            changed["speed"] = 0 if cmd["speed"] == "normal" else max(-2, min(2, level + cmd["speed"]))
        pref = record(doc, changed)
        if "voice" in changed:
            pref["voice"] = changed["voice"]
        if "speed" in changed:
            if changed["speed"]:
                pref["speed"] = changed["speed"]
            else:
                pref.pop("speed", None)
        if "style" in changed:
            styles = [s for s in p.list_value(pref.get("style")) if s in p.STYLES and s != changed["style"]]
            pref["style"] = (styles + [changed["style"]])[-3:]
        return doc
    p.save(update, path=path, now=stamp)

    parts = []
    if "voice" in changed:
        parts.append(f"{ON_NEXT} I'll use {p._say_voice(ENGINE, changed['voice'])}.")
    if "speed" in changed:
        level = changed["speed"]
        parts.append(f"{ON_NEXT} I'll talk " + (f"{p.SPEEDS[level]}." if level else "at my usual pace."))
    if "style" in changed:
        parts.append(f"{ON_NEXT} I'll sound {changed['style']}.")
    if "voice" in changed and offer_preview:
        parts.append("Want to hear it? Say preview.")
    return {"ok": True, "kind": kind, "voice": changed.get("voice", current), "changed": changed,
            "say": " ".join(parts)}


def is_owner(device) -> bool:
    """Paired device tokens are Kevin's. A z0bridge voice identity (native identity) is not an owner writer."""
    return isinstance(device, str) and bool(device) and not device.startswith("z0bridge:")


class VoiceGate:
    """Per-call binding of voice-preference requests to finalized owner turns."""

    def __init__(self, call, *, owner: bool, capabilities=(), clock=time.monotonic, timer=threading.Timer,
                 path: Path | None = None):
        self.call, self.owner = call, owner
        self.capable = PREVIEW_CAPABILITY in set(capabilities or ())
        self.clock, self.timer, self.path = clock, timer, path
        self.lock = threading.Lock()
        self.turns: dict[str, tuple[str, float]] = {}  # finalized user turn id -> (transcript, at)
        self.latest = ""  # latest finalized user turn id
        self.held: dict[str, tuple[str, str, object]] = {}  # turn id -> (delegation id, text, timer)
        self.answered: dict[str, dict] = {}  # turn id -> result (one write per turn, ever)
        self.pending: dict[str, object] = {}  # turn id -> grace timer for a command with no delegation yet
        self.released: set[str] = set()  # turns whose delegation already went to ordinary routing
        self.log: list[dict] = []  # bounded audit of decisions (no transcript text)

    # -- events from LiveCall (reader thread) ------------------------------------------------
    def owns(self, turn_id: str) -> bool:
        with self.lock:
            return bool(turn_id) and (turn_id in self.answered or turn_id in self.pending or turn_id in self.held)

    def delegation(self, did: str, text: str, turn_id: str) -> bool:
        """True when this gate answers the delegation (the caller must not route it to Hermes)."""
        with self.lock:
            if turn_id and turn_id in self.answered:
                done = self.answered[turn_id]
            else:
                done = None
        if done is not None:
            self._speak(did, done["say"])  # the turn already wrote once; repeat its receipt, never re-apply
            return True
        if not self._voice_like(text) and not (turn_id and self._finalized_command(turn_id)):
            if turn_id:
                with self.lock:
                    self.released.add(turn_id)  # routed as ordinary work; the gate never answers this turn
            return False
        if not turn_id:
            # A paraphrase with no user turn cannot be bound to Kevin's words.
            if self._looks_like_command(text):
                self._note("unbound", did=did)
                self._speak(did, NOT_CONFIRMED)
                return True
            return False
        with self.lock:
            timer = self.pending.pop(turn_id, None)
            finalized = turn_id in self.turns
        if timer is not None:
            timer.cancel()
        if finalized:
            self.call.later(lambda: self._resolve(turn_id, did, text))
            return True
        with self.lock:
            t = self.timer(TRANSCRIPT_WAIT_S, self._expire, args=(turn_id,))
            t.daemon = True
            self.held[turn_id] = (did, text, t)
        t.start()
        return True

    def user_turn(self, turn_id: str, transcript: str):
        """A finalized owner transcript arrived (provider ASR of what Kevin said, not the model's words)."""
        if not turn_id:
            return
        now = self.clock()
        with self.lock:
            self.turns[turn_id] = (transcript, now)
            self.latest = turn_id
            for old in [k for k, (_, at) in self.turns.items() if now - at > TURN_MAX_AGE_S * 4]:
                self.turns.pop(old, None)
            held = self.held.pop(turn_id, None)
        if held is not None:
            did, text, timer = held
            timer.cancel()
            self.call.later(lambda: self._resolve(turn_id, did, text))
            return
        if self._command(transcript) is None:
            return
        # Kevin asked; the model may answer without delegating. Speak the receipt ourselves after a grace.
        with self.lock:
            if turn_id in self.answered or turn_id in self.pending or turn_id in self.released:
                return
            t = self.timer(DELEGATION_GRACE_S, self._grace, args=(turn_id,))
            t.daemon = True
            self.pending[turn_id] = t
        t.start()

    def close(self):
        with self.lock:
            timers = [t for _, _, t in self.held.values()] + list(self.pending.values())
            self.held.clear()
            self.pending.clear()
        for t in timers:
            t.cancel()

    # -- resolution ------------------------------------------------------------------------------
    def _expire(self, turn_id):
        """No finalized transcript for the delegation's turn: never write from the paraphrase."""
        with self.lock:
            held = self.held.pop(turn_id, None)
        if held is None or self.call.closed.is_set():
            return
        did, text, _ = held
        if self._looks_like_command(text):
            self._note("missing_transcript", turn=turn_id)
            self._speak(did, NOT_CONFIRMED)
        else:
            self.call.delegator.delegate(self.call, did, text)  # ordinary work that merely mentioned voice

    def _grace(self, turn_id):
        with self.lock:
            if self.pending.pop(turn_id, None) is None:
                return
        if not self.call.closed.is_set():
            self._resolve(turn_id, "", "")

    def _resolve(self, turn_id, did, text) -> bool:
        with self.lock:
            if turn_id in self.answered:
                result = self.answered[turn_id]
            else:
                result = None
            entry = self.turns.get(turn_id)
            latest = self.latest
        if result is None:
            if entry is None:
                result = {"say": NOT_CONFIRMED, "write": False, "why": "missing_transcript"}
            else:
                transcript, at = entry
                cmd = self._command(transcript)
                if cmd is None:
                    if did:
                        self.call.delegator.delegate(self.call, did, text)
                    return True
                if turn_id != latest or self.clock() - at > TURN_MAX_AGE_S:
                    result = {"say": NOT_CONFIRMED, "write": False, "why": "stale_transcript"}
                else:
                    result = self._apply(transcript, cmd, turn_id)
            with self.lock:
                result = self.answered.setdefault(turn_id, result)
            self._note(result.get("why", result.get("kind", "")), turn=turn_id, write=result.get("write", False))
        if did:
            self._speak(did, result["say"])
        else:
            self._speak_session(result["say"])
        return True

    def _apply(self, transcript, cmd, turn_id) -> dict:
        kind = cmd["kind"]
        unsupported = (kind in {"clip", "undo"}
                       or (kind == "set" and any(k in cmd for k in ("length", "rule"))))
        if unsupported:
            return {"say": UNSUPPORTED, "write": False, "why": "unsupported"}
        writes = kind in {"set", "reset"}
        if writes and not self.owner:
            return {"say": NOT_OWNER, "write": False, "why": "not_owner"}
        if kind == "preview":
            return self._preview(cmd, turn_id)
        try:
            result = apply(transcript, cmd, path=self.path, offer_preview=self.capable)
        except OSError:
            return {"say": SAVE_FAILED, "write": False, "why": "save_failed"}
        return {**result, "write": writes and bool(result.get("ok"))}

    def _preview(self, cmd, turn_id) -> dict:
        p = prefs()
        voice = (saved_voice(self.path) or default_voice()) if cmd.get("pending") else p.pick(cmd, ENGINE)
        if not voice:
            return {"ok": False, "say": f"{str(cmd.get('name') or 'That').capitalize()} isn't a phone call voice. "
                                        f"Try {p.options(ENGINE)}.", "write": False, "why": "preview_unknown_voice"}
        if not self.owner:
            return {"say": NOT_OWNER.replace("change my voice", "play voice samples"), "write": False,
                    "why": "not_owner"}
        if not self.capable:
            return {"say": f"This app can't play samples yet. Say use {voice.capitalize()} to pick it for the "
                           f"{NEXT_CALL}.", "write": False, "why": "preview_unsupported_client"}
        store = self.call.store
        with store.preview_lock:
            store.preview_grants[self.call.sid] = (ENGINE + ":" + voice, time.monotonic() + 120.0)
        # The phone plays the sample on its own output after this turn; the live call is not touched.
        store.publish("", action="voice_preview", sid=self.call.sid, source="voice-preview:" + turn_id,
                      params={"voice": voice, "engine": ENGINE, "endpoint": "/v1/voice/preview",
                              "session_id": self.call.sid})
        return {"ok": True, "kind": "preview", "voice": voice, "say": f"Here's {voice.capitalize()}.",
                "write": False}

    # -- helpers -----------------------------------------------------------------------------------
    def _command(self, transcript):
        try:
            return prefs().command(transcript)
        except Exception:
            return None

    def _voice_like(self, text) -> bool:
        if VOICE_WORDS.search(text or ""):
            return True
        try:
            names = prefs()._NAME
        except Exception:
            return False
        return bool(re.search(r"\b(?:" + names + r")\b", text or "", re.I))

    def _looks_like_command(self, text) -> bool:
        return self._command(text) is not None

    def _finalized_command(self, turn_id) -> bool:
        with self.lock:
            entry = self.turns.get(turn_id)
        return bool(entry) and self._command(entry[0]) is not None

    def _speak(self, did, say):
        from . import bidi_protocol as bp

        if not self.call.closed.is_set():
            self.call.append(did, bp.final_message(say))

    def _speak_session(self, say):
        from . import bidi_protocol as bp

        if not self.call.closed.is_set():
            self.call.append("recovered-voice-pref", bp.final_message(say))

    def _note(self, outcome, **fields):
        if len(self.log) < 50:
            self.log.append({"outcome": outcome, **fields})
        LOG.info("voice preference session=%s outcome=%s %s", self.call.sid, outcome, fields)
