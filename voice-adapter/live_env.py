"""The call's live environment: where this voice runs, read from live sources, never from defaults.

Voice engines need current runtime context, not a static description of the client.

`gather` reads every fact from the place that owns it (the live voice leg, the release directory, the plugin
manifest, the Hermes profile config and session store, the TV server, the lane layout, the ESTOP sentinel, the
kanban board, the disk). A fact whose source cannot be read is None and renders as "unknown"; nothing here
substitutes a default as a fact. `render` turns the facts into one plain block; `stable` is the part whose change
is worth a refresh (the clock alone is not, except every CLOCK_REFRESH seconds).

Pure functions plus small read-only readers; the Call (mobile_live.py) owns delivery to the voice engines and lanes.
"""
from __future__ import annotations

import errno
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import time
from pathlib import Path

UNKNOWN = "unknown"
HOME = Path.home()
POLL_SECONDS = float(os.environ.get("Z0LIVE_ENV_POLL", "10"))
CLOCK_REFRESH = float(os.environ.get("Z0LIVE_ENV_CLOCK_REFRESH", "600"))  # a clock-only refresh at most this often
TV_URL = os.environ.get("Z0LIVE_TV_URL", "http://127.0.0.1:8793")
TV_PORT = 8002
TV_APP_FRESH_S = float(os.environ.get("Z0LIVE_TV_APP_FRESH_S", "45"))
TV_GUIDANCE = ("Never say the TV is off, unreachable, or not responding based on the environment note alone. "
               "Ask a lane to check the TV if asked about power or reachability. If only the app is out of the "
               "foreground, say the TV app isn't on screen. A TV network probe does not identify the active input.")

ENGINE_LABEL = {"gpt-live": "GPT-Live (OpenAI, ChatGPT subscription voice)", "grok": "Grok Voice (xAI)",
                "local": "the local voice engine (smart-turn, Liquid ASR/TTS and Gemma on this host)"}
HEADER = ("Live environment (read from live sources; 'unknown' means no source answered, so say you don't know "
          "rather than guess). It replaces any earlier environment note. Use it to answer questions about what this "
          "call runs on, which voice or model you are, when the call started, the time, the TV, lanes, guests and "
          "whether work is running. Background, not a request: never read it aloud unprompted. " + TV_GUIDANCE)


def _hermes_home(profile: str = "", home: Path | None = None) -> Path:
    root = (home or HOME) / ".hermes"
    return root / "profiles" / profile if profile and profile != "default" else root


def _yaml_block(text: str, key: str) -> list[str]:
    """The indented lines under a top-level `key:` (a tiny reader: the adapter's venv has no yaml)."""
    out, inside = [], False
    for line in text.splitlines():
        if re.match(rf"^{re.escape(key)}:\s*(#.*)?$", line):
            inside = True
            continue
        if inside:
            if line and not line[0].isspace() and not line.lstrip().startswith("#"):
                break
            out.append(line)
    return out


def _scalar(value: str) -> str:
    value = value.split(" #", 1)[0].strip()
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'" else value


def plugin_info(root: Path) -> dict | None:
    """name/version from the release's plugin.yaml (the z0live Hermes plugin manifest), None when unreadable."""
    try:
        text = (root / "plugin.yaml").read_text()
    except OSError:
        return None
    fields = {}
    for key in ("name", "version"):
        m = re.search(rf"^{key}:\s*(.+)$", text, re.M)
        if m:
            fields[key] = _scalar(m.group(1))
    return fields or None


def plugin_enabled(profile: str = "", name: str = "z0live", home: Path | None = None) -> bool | None:
    """Whether the profile's config lists the plugin under plugins.enabled; None when the config can't be read."""
    try:
        text = (_hermes_home(profile, home) / "config.yaml").read_text()
    except OSError:
        return None
    enabled, inside = [], False
    for line in _yaml_block(text, "plugins"):
        stripped = line.strip()
        if re.match(r"^enabled:\s*\[", stripped):
            enabled += [_scalar(x) for x in stripped.split("[", 1)[1].rstrip("]").split(",") if x.strip()]
            inside = False
        elif re.match(r"^enabled:\s*$", stripped):
            inside = True
        elif inside and stripped.startswith("- "):
            enabled.append(_scalar(stripped[2:]))
        elif inside and stripped and not stripped.startswith("#"):
            inside = False
    return name in enabled


def profile_model(profile: str = "", home: Path | None = None) -> dict | None:
    """{model, provider} the profile's config sets for its chats (model.default / model.provider)."""
    try:
        text = (_hermes_home(profile, home) / "config.yaml").read_text()
    except OSError:
        return None
    out = {}
    for line in _yaml_block(text, "model"):
        m = re.match(r"^\s+(default|provider):\s*(.+)$", line)
        if m:
            out["model" if m.group(1) == "default" else "provider"] = _scalar(m.group(2))
    return out or None


def session_model(profile: str, session_id: str, home: Path | None = None) -> str | None:
    """The model the bound chat session actually ran with (state.db sessions.model), read-only."""
    if not session_id:
        return None
    db = _hermes_home(profile, home) / "state.db"
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        try:
            row = con.execute("SELECT model FROM sessions WHERE id = ?", (session_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return str(row[0]) if row and row[0] else None


def dispatch_state(profile: str = "", home: Path | None = None) -> dict | None:
    """Hermes' global emergency stop (agent/estop.py: an ESTOP sentinel in the profile home or the fleet root pauses
    new kanban/cron/gateway work). {"paused": False} when no sentinel exists; None when the homes can't be read."""
    paths = [_hermes_home(profile, home) / "ESTOP", _hermes_home("", home) / "ESTOP"]
    try:
        found = next((p for p in dict.fromkeys(paths) if p.exists()), None)
    except OSError:
        return None
    if found is None:
        return {"paused": False}
    state = {"paused": True, "reason": None, "since": None}
    try:
        raw = json.loads(found.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            state.update(reason=raw.get("reason") or None, since=raw.get("engaged_at") or None)
    except (OSError, ValueError):
        pass  # an empty/corrupt sentinel still pauses (fail safe, as Hermes treats it)
    return state


def board_counts(cards) -> dict | None:
    """Card counts by status from the kanban board reader (live_status.kanban_db), None when it fails."""
    try:
        rows = cards()
    except Exception:  # noqa: BLE001 - an unreadable board is unknown, never zero
        return None
    counts: dict[str, int] = {}
    for row in rows or []:
        status = str((row or {}).get("status") or "")
        if status and status not in ("archived", "done"):
            counts[status] = counts.get(status, 0) + 1
    return counts


def disk_free(path: Path | None = None) -> dict | None:
    try:
        usage = shutil.disk_usage(path or HOME)
    except OSError:
        return None
    return {"free_gb": round(usage.free / 1e9, 1), "pct": round(100 * usage.free / usage.total, 1)}


def tv_now(timeout: float = 0.8) -> dict | None:
    """The TV server's /api/now: the page assigned to the app, not proof that it's on screen."""
    import urllib.request
    try:
        with urllib.request.urlopen(TV_URL + "/api/now", timeout=timeout) as r:
            data = json.loads(r.read())
    except Exception:  # noqa: BLE001 - the TV server is optional
        return None
    if not isinstance(data, dict):
        return None
    show = data.get("show") if isinstance(data.get("show"), dict) else {}
    return {"page": show.get("view") or None, "title": data.get("title") or None}


def tv_network() -> dict:
    """Check TCP on the configured Samsung IP without sending commands or reading PowerState."""
    try:
        ip = str(ipaddress.ip_address(os.environ.get("Z0LIVE_TV_IP", "")))
    except ValueError:
        return {}
    # Refused means the TV answered. Only a timeout says nothing answered. Other errors (EHOSTUNREACH also comes from
    # macOS Local Network privacy denying this process) leave reachability unknown, with the error named.
    error = None
    try:
        with socket.create_connection((ip, TV_PORT), timeout=0.8):
            reachable = True
    except ConnectionRefusedError:
        reachable = True
    except TimeoutError:
        reachable = False
    except OSError as exc:
        reachable, error = None, errno.errorcode.get(exc.errno or 0, type(exc).__name__)
    return {"reachable": reachable, "checked_at": time.time(), "error": error}


def tv_heartbeat_at(state: dict | None, observed_at: float) -> float | None:
    age = (state or {}).get("app_age_s")
    if isinstance(age, (int, float)) and not isinstance(age, bool) and 0 <= age < observed_at:
        return observed_at - age
    return None


def tv_foreground(heartbeat_at: float | None, now: float) -> bool | None:
    return None if heartbeat_at is None else now - heartbeat_at <= TV_APP_FRESH_S


CLIENT_WORDS = (("phone", re.compile(r"\b(android|iphone|ipad|ios|mobile)\b", re.I)),
                ("desktop", re.compile(r"\b(electron|windows nt|macintosh|mac os x|x11|linux x86_64)\b", re.I)))


def client_surface(headers, data=None) -> str | None:
    """phone/desktop from what the client itself sent: an explicit X-Hermes-Client-Platform header or a
    client.platform field in the session body, else its User-Agent. None when nothing says (never assumed)."""
    explicit = ""
    if isinstance(data, dict):
        client = data.get("client")
        explicit = str((client or {}).get("platform") or "") if isinstance(client, dict) else ""
    explicit = explicit or str((headers or {}).get("X-Hermes-Client-Platform") or "")
    for text in (explicit, str((headers or {}).get("User-Agent") or "")):
        low = text.strip().lower()
        if low in ("phone", "desktop"):
            return low
        for name, words in CLIENT_WORDS:
            if words.search(text):
                return name
    return None


def _clock(epoch: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(epoch))


def _date(epoch: float) -> str:
    return time.strftime("%A %Y-%m-%d %H:%M %Z", time.localtime(epoch))


def _minutes(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    h, m = divmod(seconds // 60, 60)
    return f"{h} h {m} min" if h else f"{m} min"


def _v(value) -> str:
    return UNKNOWN if value in (None, "") else str(value)


def stable(facts: dict) -> str:
    """The facts whose change is worth telling the voice now. Left out, because they drift with every poll and a
    clock refresh (or the next real change) carries them: the clock, free disk, board counts, the number of conductor
    lanes running and the times of TV observations. The dispatch pause itself is in."""
    keep = {k: v for k, v in facts.items() if k not in ("now", "disk", "board")}
    if isinstance(keep.get("tv"), dict):
        keep["tv"] = {k: v for k, v in keep["tv"].items() if k not in ("checked_at", "heartbeat_at")}
    if isinstance(keep.get("lanes"), dict):
        keep["lanes"] = {k: v for k, v in keep["lanes"].items() if k != "running"}
    return json.dumps(keep, sort_keys=True, default=str)


def render(facts: dict, now: float | None = None) -> str:
    """One plain block. `now` re-stamps the clock and elapsed time without re-reading any source."""
    now = facts.get("now") if now is None else now
    plugin = facts.get("plugin") or {}
    enabled = facts.get("plugin_enabled")
    profile = facts.get("profile") or "default"
    lines = [HEADER]

    on = {True: "enabled", False: "not listed as enabled", None: "enablement unknown"}[enabled]
    lines.append(f"- Running inside: z0live (voice stack for Hermes), release {_v(facts.get('release'))}, adapter rev "
                 f"{_v(facts.get('rev'))}; the {plugin.get('name') or 'z0live'} Hermes plugin "
                 f"v{_v(plugin.get('version'))} is {on} in Hermes profile {profile}.")
    lines.append(f"- Caller's device: {_v(facts.get('client'))}.")

    engine = facts.get("engine")
    voice = f"- Voice engine on this call: {ENGINE_LABEL.get(engine, _v(engine))}, model {_v(facts.get('model'))}"
    voice += f", voice {facts['voice']}." if facts.get("voice") else "."
    nxt = facts.get("next_engine")
    if nxt and nxt != engine:
        voice += (f" The engine setting now says {ENGINE_LABEL.get(nxt, nxt)}; that applies to the next call, this call "
                  f"stays on {ENGINE_LABEL.get(engine, _v(engine))}.")
    elif nxt is None:
        voice += " The engine setting for the next call could not be read."
    lines.append(voice)

    chat = facts.get("chat_model") or {}
    source = {"session": "from the chat this call is bound to", "config": "the profile's configured chat model"}.get(
        chat.get("source"), "")
    lines.append(f"- Hermes behind the call: profile {profile}; chat model {_v(chat.get('model'))}"
                 + (f" via {chat['provider']}" if chat.get("provider") else "") + (f" ({source})" if source else "")
                 + ("; bound to a chat" if facts.get("chat") else "; not bound to a chat yet") + ".")

    started = facts.get("started")
    if started and now:
        lines.append(f"- This call started at {_clock(started)} ({_date(started)}); {_minutes(now - started)} ago "
                     f"as of {_clock(now)}.")
    else:
        lines.append("- Call start: unknown.")
    lines.append(f"- Local time when this note was written: {_date(now) if now else UNKNOWN}.")

    tv = facts.get("tv") or {}
    network = {True: "reachable", False: "unreachable", None: UNKNOWN}[tv.get("reachable")]
    checked_at = tv.get("checked_at")
    error = f" failed: {tv['error']}" if tv.get("error") else ""
    probe = f"TCP :{TV_PORT}{error}, {_minutes(now - checked_at)} ago" if now and checked_at else "no probe result"
    lines.append(f"- TV network: {network} ({probe}).")
    foreground = {True: "in foreground", False: "not in foreground", None: UNKNOWN}[tv.get("foreground")]
    heartbeat_at = tv.get("heartbeat_at")
    heartbeat = f"{_minutes(now - heartbeat_at)} ago" if now and heartbeat_at else UNKNOWN
    page = f"; app page: {_v(tv.get('page'))}" if tv.get("foreground") is True else ""
    lines.append(f"- z0 app: {foreground} (heartbeat {heartbeat}){page}.")

    lanes = facts.get("lanes") or {}
    if lanes.get("answers") is not None:
        lines.append(f"- Answer lanes attached: {lanes['answers']} (racing on every ask sent to Hermes for an answer).")
    lane_line = f"- Lane layout: {_v(lanes.get('layout'))}"
    if lanes.get("running") is not None:
        lines.append(f"- Background TV agent jobs running: {lanes['running']}.")
    if lanes.get("call_workers") is not None:
        lane_line += f" Workers running on this call: {lanes['call_workers']}"
    lane_line += f"; conductor mode {lanes['mode']}." if lanes.get("mode") else "."
    lines.append(lane_line)

    guests = facts.get("guests")
    lines.append("- Second voice / guests: " + (", ".join(guests) if guests else ("none" if guests == [] else UNKNOWN))
                 + ".")

    dispatch = facts.get("dispatch")
    if dispatch is None:
        work = "Hermes work dispatch: unknown"
    elif dispatch.get("paused"):
        work = ("Hermes work dispatch: PAUSED (global emergency stop" + (f", since {dispatch['since']}" if
                dispatch.get("since") else "") + (f", reason: {dispatch['reason']}" if dispatch.get("reason") else "")
                + "); no new kanban cards, cron jobs or chat turns start until it is lifted. Say so when asked about "
                "progress.")
    else:
        work = "Hermes work dispatch: running (no emergency stop)"
    board = facts.get("board")
    work += "; board: " + (", ".join(f"{n} {s}" for s, n in sorted(board.items())) if board else
                           ("no open cards" if board == {} else UNKNOWN))
    disk = facts.get("disk")
    work += f"; home disk free: {disk['free_gb']} GB ({disk['pct']}%)." if disk else "; home disk free: unknown."
    lines.append("- " + work)
    return "\n".join(lines)
