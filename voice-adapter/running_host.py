"""Host-path asks go to the Hermes host that is already running for the profile (desktop/hermes_host.py's API
server) instead of starting a fresh `hermes chat --oneshot` process per ask (t_9bc7048d, Kevin 12-01). The
12-01 acceptance test timed the per-ask process at 12-18 s for "what time is it". The warm host has the
profile's tools and the same state.db, so a voice session continues across both routes.

Which host serves a profile: a guest host (guest_join.port + ~/.config/z0live/guest-hosts/<profile>.key), or the
primary host (Z0LIVE_PRIMARY_HOST_PORT, default 8644, key $Z0LIVE_DATA/.hermes-api-key) for
Z0LIVE_PRIMARY_HOST_PROFILE. The default profile has none. ask() returns None when no host is configured or the host fails; the caller then
runs the old per-ask process, so an ask is never lost. Default OFF; on: Z0LIVE_RUNNING_HOST=on. Not on by default yet:
on 12-01 tek's warm host took its chat-time northstar nudge and opened 3 kanban cards while answering "what time
is it" (oneshot runs skip those). Gate chat-turn nudges off api_server voice sessions first.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import urllib.error
import urllib.request
import uuid


def enabled(env=os.environ) -> bool:
    return str(env.get("Z0LIVE_RUNNING_HOST", "off")).strip().lower() in ("1", "on", "true", "yes")


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def endpoint(profile: str, env=os.environ) -> tuple[int, Path] | None:
    """(loopback port, key file) of the running host serving this profile, or None."""
    profile = (profile or "").strip()
    if not profile:  # the default profile has no running host of its own
        return None
    if profile == str(env.get("Z0LIVE_PRIMARY_HOST_PROFILE", "")).strip():
        data = Path(env.get("Z0LIVE_DATA") or _home() / ".local/share/z0live/core")
        try:
            port = int(env.get("Z0LIVE_PRIMARY_HOST_PORT", "8644"))
        except ValueError:
            return None
        return (port, data / ".hermes-api-key") if 1 <= port <= 65535 else None
    try:
        import guest_join
        port = guest_join.port(profile)
    except Exception:  # noqa: BLE001 - no join table: no guest host
        port = None
    if not port:
        return None
    return port, _home() / ".config/z0live/guest-hosts" / f"{profile}.key"


def new_session(profile: str) -> str:
    return f"z0live-voice-{profile or 'primary'}-{uuid.uuid4().hex[:12]}"


def ask(request: str, profile: str, session: str, timeout: float, env=os.environ) -> tuple[str, str] | None:
    """(answer, session id) from the running host, or None (not configured, unreachable, refused, empty)."""
    if not enabled(env):
        return None
    point = endpoint(profile, env)
    if point is None:
        return None
    port, key_file = point
    try:
        key = key_file.read_text().strip()
    except OSError:
        return None
    if not key:
        return None
    session = session or new_session(profile)
    body = json.dumps({"messages": [{"role": "user", "content": request}]}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body, method="POST",
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                          "X-Hermes-Session-Id": session})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            if response.status != 200:
                return None
            sid = response.headers.get("X-Hermes-Session-Id") or session
            answer = json.loads(response.read())["choices"][0]["message"]["content"]
    except (OSError, urllib.error.URLError, ValueError, KeyError, IndexError, TypeError):
        return None
    if not isinstance(answer, str) or not answer.strip():
        return None
    return answer.strip(), sid
