"""Immutable exact attachment of a voice call to its owner-selected Hermes session or T3 thread."""
import json
import os
import re
from pathlib import Path
import sqlite3
import shlex
import shutil
import subprocess


def target_home(profile):
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", profile):
        raise ValueError("invalid exact Hermes profile")
    return Path.home() / ".hermes" if profile == "default" else Path.home() / ".hermes" / "profiles" / profile


def validate_target(target):
    if not isinstance(target, dict) or set(target) != {"profile", "session"}:
        raise ValueError("Dash voice requires an exact attached Hermes target")
    home = target_home(target["profile"])
    sid = target["session"]
    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,200}", sid):
        raise ValueError("invalid exact Hermes session")
    try:
        with sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True, timeout=2) as db:
            row = db.execute("SELECT id FROM sessions WHERE id=? AND COALESCE(hidden,0)=0 AND COALESCE(archived,0)=0", (sid,)).fetchone()
        if not row:
            raise ValueError("attached Hermes session not found")
    except sqlite3.Error as exc:
        raise ValueError("attached Hermes profile unavailable") from exc
    return dict(target)


def bind(db, sid, target):
    db.execute("CREATE TABLE IF NOT EXISTS dash_voice_targets(sid TEXT PRIMARY KEY, target TEXT NOT NULL)")
    db.execute("INSERT INTO dash_voice_targets(sid,target) VALUES(?,?)", (sid, json.dumps(target)))


def target_for(store, sid):
    with store.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dash_voice_targets'").fetchone():
            return None
        row = db.execute("SELECT target FROM dash_voice_targets WHERE sid=?", (sid,)).fetchone()
    return json.loads(row[0]) if row else None


def t3_bin() -> str:
    """Resolve the local `t3` CLI binary for verifying and relaying attached T3 threads."""
    override = (os.environ.get("Z0LIVE_T3_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("t3")
    if found:
        return found
    candidate = Path.home() / ".local/bin/t3"
    return str(candidate)


def validate_t3_target(raw, runner=None) -> dict:
    """Validate an immutable `t3_target` attachment and verify the thread exists via `t3 thread show`."""
    if not isinstance(raw, dict):
        raise ValueError("t3code voice requires a t3_target object")
    thread_id = str(raw.get("thread_id") or "").strip()
    if not thread_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,127}", thread_id):
        raise ValueError("t3code voice requires an exact attached thread_id")
    env_id = str(raw.get("environment_id") or "").strip()
    if env_id and not re.fullmatch(r"[A-Za-z0-9_.:/@-]{1,128}", env_id):
        raise ValueError("invalid t3_target environment_id")

    run = runner or subprocess.run
    try:
        done = run(
            [t3_bin(), "thread", "show", "--json", "--messages", "0", thread_id],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if getattr(done, "returncode", 0) != 0:
            raise ValueError("attached T3 thread unavailable")
        lines = [ln for ln in (done.stdout or "").splitlines() if ln.strip().startswith("{")]
        data = json.loads(lines[-1]) if lines else {}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise ValueError("attached T3 thread unavailable") from exc

    thread = data.get("thread") if isinstance(data, dict) else None
    if not isinstance(thread, dict) or thread.get("threadId") != thread_id:
        raise ValueError("attached T3 thread not found")
    title = " ".join(str(thread.get("title") or raw.get("title") or thread_id).split())[:200]
    out = {"kind": "t3", "thread_id": thread_id, "title": title}
    if env_id:
        out["environment_id"] = env_id
    return out


def attached_instructions(store, sid, delegation_id):
    target = target_for(store, sid)
    if not target:
        return ""
    if target.get("kind") == "t3":
        title = target.get("title") or target.get("thread_id") or "attached T3 thread"
        return (
            f"\nT3 ATTACHED THREAD OVERRIDE: Every request from this call belongs to the exact attached T3 thread ({title}). "
            "Do not implement it in this backend or select another thread/session. Preserve the owner's original words and concrete details. "
            f"Run Z0LIVE_DATA={shlex.quote(str(store.directory))} {Path(__file__).resolve().parents[2]}/bin/z0live relay --session {sid} --key dash:{sid}:{delegation_id} --wait 180 \"MESSAGE\". "
            "The relay command obtains the immutable thread binding internally; never add --to. "
            "An accepted/queued receipt is not an answer: speak only its final_reply when reply_state is completed. "
            "For reply_state pending/unknown return an empty final response, no waiting/status narration. "
            "If delivery failed, state the actual blocker briefly. Never claim the attached thread replied without final_reply."
        )
    # Binding is in SQLite, never mutable app_state/context and never a most-recent heuristic.
    return ("\nDASH ATTACHED CONVERSATION OVERRIDE: Every request from this call belongs to the exact attached Hermes conversation. "
            "Do not implement it in this backend or select another session. Preserve the owner's original words and concrete details. "
            f"Run Z0LIVE_DATA={shlex.quote(str(store.directory))} {Path(__file__).resolve().parents[2]}/bin/z0live relay --session {sid} --key dash:{sid}:{delegation_id} --wait 180 \"MESSAGE\". "
            "The relay command obtains the immutable profile/session binding internally; never add --to. "
            "An accepted/queued receipt is not an answer: speak only its final_reply when reply_state is completed. "
            "For reply_state pending/unknown return an empty final response, no waiting/status narration. "
            "If delivery failed, state the actual blocker briefly. Never claim the attached Hermes replied without final_reply.")
