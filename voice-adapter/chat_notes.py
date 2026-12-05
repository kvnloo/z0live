"""Notify the bound Hermes chat when a voice call starts and ends.

Two writers, two files, serialized by a per-chat lock:
- the voice adapter (mobile_live.Call) writes ``<dir>/<profile>/<chat>.json``: the call episode bound to that chat
  (engine, start, end, summary path). A phone reconnect inside RECONNECT_S joins the open episode, so a reconnect
  never announces a second start;
- the z0live Hermes plugin's ``pre_llm_call`` hook (in the agent's process) reads it at the chat's next turn and
  returns one short, labelled note as turn context, then records what it told in ``<chat>.told.json``. Each phase
  (start, end) is told once per episode.

Hermes has no RPC that appends a row to a live chat without starting a turn, and a raw state.db insert would race
the live agent's own transcript writes, so the note rides the documented hook channel: it lands in the user
message of the chat's next turn (a voice request submitted into the chat, or the owner's next typed message) and
is kept in that turn's stored content. It is context only: never a request, never shown as the owner's words.

Privacy: no call words are written here; the chat id names only a chat the call already submits into, and the
note goes only to that chat (or its own continuation) in the same profile. The voice adapter owns profile eligibility.
stdlib only: the plugin loads this file by path.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

RECONNECT_S = 120.0  # a call that ends and restarts on the same chat within this is one call (phone reconnect)
ENDED_STALE_S = 3600.0  # an ended call's notes ride only the chat's next turns within this hour; later turns are unrelated
STALE_S = 4 * 3600.0  # an episode open this long without an end is a crashed adapter, not a live call
_SID = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
LABEL = "[z0live system note: context about the voice call, not a message from the owner; do not act on it]"
ENGINE_NAMES = {"gpt-live": "GPT-Live", "grok": "Grok Voice", "local": "the local voice"}


DEFAULT_ROOT = "~/.local/state/z0live/chat-notes"
_TEST_ROOT: list[str] = []


def root() -> Path:
    """The notes store. Under unittest a call that names no store gets a throwaway one: a test call must never tell
    the owner's real chat that a call started (same rule as the trace store, mobile_live._test_trace_guard)."""
    configured = os.environ.get("Z0LIVE_CHAT_NOTES_DIR")
    if not configured and "unittest" in sys.modules and os.environ.get("Z0LIVE_ALLOW_UNSAFE_TEST_TRACES") != "1":
        if not _TEST_ROOT:
            _TEST_ROOT.append(tempfile.mkdtemp(prefix="z0live-unittest-chat-notes-"))
        return Path(_TEST_ROOT[0])
    return Path(os.path.expanduser(configured or DEFAULT_ROOT))


def _profile_key(profile: str) -> str:
    key = (profile or "default").strip() or "default"
    return key if _SID.match(key) and key not in (".", "..") else ""


def _path(profile: str, sid: str, suffix: str = ".json", base: Path | None = None) -> Path | None:
    key = _profile_key(profile)
    if not key or not isinstance(sid, str) or not _SID.match(sid) or sid in (".", ".."):
        return None  # a malformed id never becomes a path
    return (base or root()) / key / f"{sid}{suffix}"


def _read(path: Path | None) -> dict:
    try:
        data = json.loads(path.read_text()) if path else None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, sort_keys=True)
        os.replace(tmp, path)  # readers see the old record or the new one, never half
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _serialize_call_update(fn):
    @wraps(fn)
    def wrapped(profile, sid, call_id, *args, **kwargs):
        path = _path(profile, sid, base=kwargs.get("base")) if call_id else None
        if path is None:
            return fn(profile, sid, call_id, *args, **kwargs)
        with _locked(path):
            return fn(profile, sid, call_id, *args, **kwargs)
    return wrapped


def engine_name(engine: str | None) -> str:
    return ENGINE_NAMES.get(engine or "", engine or "an unknown voice engine")


@_serialize_call_update
def call_started(profile: str, sid: str, call_id: str, engine: str, *, surface: str = "z0live",
                 requests_here: bool = True, now: float | None = None, base: Path | None = None) -> dict:
    """Record that ``call_id`` is live on chat ``sid``. Returns {"episode", "joined"}: joined=True when the call
    continues an open or just-ended episode (a reconnect), so no second start note is told."""
    path = _path(profile, sid, base=base)
    if path is None or not call_id:
        return {}
    now = time.time() if now is None else now
    rec = _read(path)
    open_ids = [c for c in rec.get("open") or [] if isinstance(c, str)]
    end = rec.get("end")
    live = rec.get("episode") and end is None and open_ids and now - float(rec.get("start") or 0) < STALE_S
    told = _read(_path(profile, sid, ".told.json", base=base))
    end_announced = told.get("episode") == rec.get("episode") and told.get("phase") == "end"
    rejoin = (rec.get("episode") and rec.get("engine") == engine and not end_announced
              and isinstance(end, (int, float)) and 0 <= now - end < RECONNECT_S)
    joined = bool(live or rejoin)
    if joined:
        rec["end"], rec["summary"], rec["ended_reason"] = None, None, None
        rec["engine"] = engine or rec.get("engine")
    else:
        rec = {"v": 1, "episode": call_id, "start": now, "end": None, "engine": engine, "surface": surface,
               "calls": [], "requests": 0, "requests_here": bool(requests_here)}
        open_ids = []
    rec["profile"], rec["session_id"] = _profile_key(profile), sid
    rec["calls"] = [*[c for c in rec.get("calls") or [] if c != call_id], call_id][-20:]
    rec["open"] = [*[c for c in open_ids if c != call_id], call_id]
    rec["updated"] = now
    _write(path, rec)
    return {"episode": rec["episode"], "joined": joined}


@_serialize_call_update
def call_ended(profile: str, sid: str, call_id: str, *, reason: str = "", requests: int = 0,
               summary: str = "", now: float | None = None, base: Path | None = None) -> bool:
    """Record that ``call_id`` ended. The episode ends when its last open call does; a call this chat never
    recorded (another chat's, or a start that never landed) changes nothing. True when the episode ended."""
    path = _path(profile, sid, base=base)
    rec = _read(path)
    if path is None or call_id not in (rec.get("open") or []):
        return False
    now = time.time() if now is None else now
    rec["open"] = [c for c in rec.get("open") or [] if c != call_id]
    rec["requests"] = int(rec.get("requests") or 0) + max(0, int(requests or 0))
    rec["updated"] = now
    if not rec["open"]:
        rec["end"], rec["ended_reason"], rec["summary"] = now, reason or None, summary or None
    _write(path, rec)
    return not rec["open"]


def _clock(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def _minutes(seconds: float) -> str:
    m = max(0, round(seconds / 60))
    return "under a minute" if m < 1 else ("1 minute" if m == 1 else f"{m} minutes")


def start_note(rec: dict) -> str:
    where = ("Requests from the call appear in this chat while it is live." if rec.get("requests_here", True)
             else "Requests from the call run in side sessions beside this chat; their answers are spoken on the call.")
    return (f"{LABEL} Voice call started {_clock(float(rec['start']))} on {rec.get('surface') or 'z0live'} via "
            f"{engine_name(rec.get('engine'))}. {where}")


def end_note(rec: dict) -> str:
    start, end = float(rec["start"]), float(rec["end"])
    n = int(rec.get("requests") or 0)
    asked = f"{n} request{'s' if n != 1 else ''} came from it" if n else "no requests came from it"
    link = f" Call summary: {rec['summary']}" if rec.get("summary") else ""
    return f"{LABEL} Voice call ended {_clock(end)} after {_minutes(end - start)}; {asked}.{link}"


def pending(rec: dict, told: dict, now: float | None = None) -> tuple[str, dict]:
    """(note text, new told record) for what this chat has not been told yet; ('', told) when nothing is new."""
    now = time.time() if now is None else now
    episode = rec.get("episode")
    if not episode or not rec.get("start"):
        return "", told
    ended = isinstance(rec.get("end"), (int, float))
    if ended and now - float(rec["end"]) >= ENDED_STALE_S:
        return "", told  # never replay a finished call into an unrelated turn hours later
    if not ended and now - float(rec.get("start") or 0) >= STALE_S:
        return "", told  # a crashed adapter's open episode: never claim a call is live hours later
    same = told.get("episode") == episode
    parts = []
    if not same or told.get("phase") not in ("start", "end"):
        parts.append(start_note(rec))
    if ended and not (same and told.get("phase") == "end"):
        parts.append(end_note(rec))
    if not parts:
        return "", told
    return "\n".join(parts), {"episode": episode, "phase": "end" if ended else "start", "at": now}


def take(profile: str, session_id: str, parent_session_id: str = "", *, base: Path | None = None,
         now: float | None = None) -> str:
    """The note for this chat's turn, once: the hook's whole job. A continuation (a chat that rolled over to a
    child session) reads its parent's record, but the told state is the record's own, so each phase is told once."""
    for sid in (session_id, parent_session_id):
        path = _path(profile, sid or "", base=base)
        if path is None or not path.is_file():
            continue
        with _locked(path):
            rec = _read(path)
            if not rec or rec.get("session_id") != sid or rec.get("profile") != _profile_key(profile):
                continue
            told_path = _path(profile, sid, ".told.json", base=base)
            text, told = pending(rec, _read(told_path), now)
            if text and told_path:
                _write(told_path, told)  # recorded before return; concurrent turns cannot repeat a note
            return text
    return ""


def write_summary(profile: str, call_id: str, lines: list[str], *, base: Path | None = None) -> str:
    """A small markdown summary of an ended call (facts only, no call words); returns its path, '' on failure."""
    key = _profile_key(profile)
    if not key or not _SID.match(call_id or ""):
        return ""
    path = (base or root()) / key / "calls" / f"{call_id}.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines).rstrip() + "\n")
    except OSError:
        return ""
    return str(path)
