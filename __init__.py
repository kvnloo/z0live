"""Hermes tools for a separately installed z0live voice stack.

Status and configuration use local files and a lane-server health probe. The
opt-in progress tool sends text to the local adapter, which passes it to the
call's voice provider. See the README for the stack's privacy disclosure.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
TOOLSET = "z0live"
ENGINES = {"gpt-live": "voice_plan", "grok": "grok_voice", "local": "on_device"}
GUESTS = ("grok", "off")
TIERS = ("fast", "medium", "slow")
SUMMARY_EVENTS = ("delegation.start", "lanes.spoken", "delegation.done", "delegation.failed", "engine.unavailable",
                  "guest.said", "guest.failed")
DEFAULTS = {
    "z0live_repo": "",  # empty = this plugin's own tree
    "lanes_file": "~/.z0int/config/z0live-lanes.json",
    "tiers_file": "~/.config/z0live/tiers.json",
    "layout_file": "~/.config/z0live/layout.json",
    "voices_file": "~/.config/z0live/voices.json",
    "traces_dir": "~/.local/share/z0live/voice-traces",
    "lane_url": "http://127.0.0.1:8646",
    "broker_url": "http://127.0.0.1:8791",
    "device_token_file": "~/.config/z0live/hermes-mobile-relay.token",
}


def _path(value: str | Path) -> Path:
    return Path(os.path.expanduser(str(value)))


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _engine(lanes_file: Path) -> str:
    try:
        actor = _read_json(lanes_file)["lanes"]["voice"]["actor"]
    except (TypeError, KeyError):
        return "gpt-live (no lanes config)"
    return next((name for name, a in ENGINES.items() if a == actor), actor)


def _lane_server(url: str) -> str:
    try:
        base = urlsplit(url)
        if base.scheme != "http" or base.hostname not in ("127.0.0.1", "::1"):
            return "unknown (lane_url must use loopback HTTP)"
        conn = HTTPConnection(base.hostname, base.port, timeout=2)
        try:
            conn.request("GET", base.path.rstrip("/") + "/health")
            with conn.getresponse() as response:
                status = response.status
        finally:
            conn.close()
    except (OSError, HTTPException, ValueError) as exc:
        return f"down ({type(exc).__name__})"
    if status in (404, 405, 501):
        return "unknown (/health not supported)"
    return "up" if status == 200 else f"error {status}"


def latest_call(traces: Path) -> Dict[str, Any]:
    """The newest call trace, summarized: when, how long, engine, and what the lanes, guest and Hermes did."""
    files = sorted(traces.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime) if traces.is_dir() else []
    if not files:
        return {"calls": 0}
    newest, counts, first, last, engine, close = files[-1], {}, None, None, None, None
    for line in newest.read_text(errors="ignore").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        first = e.get("wall") if first is None else first
        last = e.get("wall", last)
        ev = e.get("ev", "")
        if ev == "call.created":
            engine = e.get("engine")
        if ev == "call.closed":
            close = e.get("reason")
        if ev in SUMMARY_EVENTS:
            counts[ev] = counts.get(ev, 0) + 1
    return {"calls": len(files), "trace": str(newest), "engine": engine,
            "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(first)) if first else None,
            "seconds": round(last - first, 1) if first and last else None,
            "open": close is None and last is not None and time.time() - last < 60, "closed_reason": close,
            "events": counts}


def make_status(cfg):
    def handle(args: Dict[str, Any], **_kw: Any) -> str:
        try:
            layout = _layout_module().load(_path(cfg("layout_file")))
            tiers = (_layout_module().tiers(layout) if layout else _read_json(_path(cfg("tiers_file")))) \
                or "defaults in voice-adapter/tiers.py"
            guest = (_read_json(_path(cfg("voices_file"))) or {}).get("guest") or "off"
            return json.dumps({"engine": _engine(_path(cfg("lanes_file"))), "guest": guest, "tiers": tiers,
                               "lane_server": _lane_server(cfg("lane_url")),
                               "latest_call": latest_call(_path(cfg("traces_dir")))}, ensure_ascii=False)
        except Exception as exc:  # a tool handler never raises
            logger.warning("z0live: status failed (%s)", type(exc).__name__)
            return json.dumps({"error": f"z0live_status failed: {type(exc).__name__}"})
    return handle


def valid_tiers(tiers: Any) -> bool:
    return isinstance(tiers, dict) and bool(tiers) and all(
        t in TIERS and isinstance(v, list) and v and all(
            isinstance(b, dict) and b.keys() == {"provider", "model"}
            and all(isinstance(s, str) and s.strip() for s in b.values()) for b in v
        ) for t, v in tiers.items())


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=1))
    tmp.replace(path)  # atomic: the adapter reads these files while calls run


def make_configure(cfg):
    def handle(args: Dict[str, Any], **_kw: Any) -> str:
        args, done = args or {}, {}
        try:
            engine, guest, reset = args.get("engine"), args.get("guest"), args.get("reset_tiers", False)
            if "engine" in args and (not isinstance(engine, str) or engine not in ENGINES):
                return json.dumps({"error": f"engine must be one of {sorted(ENGINES)}"})
            if "guest" in args and guest not in GUESTS:
                return json.dumps({"error": f"guest must be one of {list(GUESTS)}"})
            if not isinstance(reset, bool) or (reset and "tiers" in args):
                return json.dumps({"error": "pass reset_tiers=true to reset; do not also pass tiers"})
            if "tiers" in args and not valid_tiers(args["tiers"]):
                return json.dumps({"error": "tiers must map fast/medium/slow to [{provider, model}, ...]"})
            if engine:
                cli = _path(cfg("z0live_repo") or ROOT) / "bin" / "z0live"
                env = {**os.environ, "Z0LIVE_LANES": str(_path(cfg("lanes_file")).absolute())}
                out = subprocess.run([sys.executable, str(cli), "engine", engine], capture_output=True, text=True,
                                     timeout=30, env=env)
                if out.returncode != 0:
                    return json.dumps({"error": "z0live engine failed", "detail": out.stderr.strip()[-300:]})
                done["engine"] = engine
            if guest:
                _write_json(_path(cfg("voices_file")), {"guest": "" if guest == "off" else guest})
                done["guest"] = guest
            layout_file = _path(cfg("layout_file"))
            if (reset or "tiers" in args) and layout_file.is_file():
                # The layout wins over tiers.json once it exists, so tier edits go into it (one source of truth).
                mod = _layout_module()
                try:
                    voice = mod.VOICE_DEFAULT if reset else mod.from_tiers(args["tiers"])
                    mod.change(lambda lay: {**lay, "voice": voice}, by="z0live_configure", path=layout_file)
                except ValueError as exc:
                    return json.dumps({"error": str(exc)})
                done["tiers"] = "defaults" if reset else args["tiers"]
            elif reset:
                _path(cfg("tiers_file")).unlink(missing_ok=True)
                done["tiers"] = "defaults"
            elif "tiers" in args:
                _write_json(_path(cfg("tiers_file")), args["tiers"])
                done["tiers"] = args["tiers"]
            if not done:
                return json.dumps({"error": "nothing to change: pass engine, guest, tiers or reset_tiers"})
            return json.dumps({"ok": True, "applied": done,
                               "note": "engine and guest apply from the next call; tiers from the next request"})
        except Exception as exc:  # a tool handler never raises
            logger.warning("z0live: configure failed (%s)", type(exc).__name__)
            return json.dumps({"error": f"z0live_configure failed: {type(exc).__name__}"})
    return handle


def _desktop_module(name):
    package = "_z0live_plugin_desktop"
    if package not in sys.modules:
        spec = importlib.util.spec_from_file_location(package, ROOT / "desktop/z0live_desktop/__init__.py")
        if spec is None or spec.loader is None:
            raise ImportError("z0live desktop package is missing")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[package] = module
    return importlib.import_module(f"{package}.{name}")


def _layout_module():
    """voice-adapter/lane_layout.py by path (stdlib only): the same store the call and the TV conductor read."""
    name = "_z0live_plugin_lane_layout"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "voice-adapter/lane_layout.py")
        if spec is None or spec.loader is None:
            raise ImportError("z0live lane_layout is missing")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


LAYOUT_ACTIONS = ("list", "add", "remove", "set")


def make_lanes(cfg, installed):
    def layout(args, request):
        mod, path = _layout_module(), _path(cfg("layout_file"))
        began = time.monotonic()
        if args.get("action"):
            out = mod.act(args["action"], args.get("model") or "", args.get("count"), args.get("role") or "",
                          by="hermes", path=path)
        else:
            out = mod.run(request, by="hermes", path=path) if request else mod.act("list", path=path)
            if out is None:
                return None
        out["ms"] = round((time.monotonic() - began) * 1000, 1)
        out["file"] = str(path)
        return out

    def handle(args: Dict[str, Any], **_kw: Any) -> str:
        args = args or {}
        try:
            request = (args.get("request") or "").strip()
            if args.get("action") or request.lower() != "board" and not request.lower().startswith("board "):
                try:
                    out = layout(args, request)
                except ValueError as exc:  # LayoutError: unknown model, caps
                    return json.dumps({"ok": False, "error": str(exc)})
                if out is not None:
                    return json.dumps(out, ensure_ascii=False)
            request = request[6:].strip() if request.lower().startswith("board") else request
            if not installed():
                return json.dumps({"ok": False, "error": "z0live stack not configured"})
            path = _path(cfg("lanes_file"))
            intent = _desktop_module("lanes_intent")
            if not request or request == "status":
                live = intent.lanes.Lanes(path)
                return json.dumps({"ok": True, **live.status(), "say": intent.describe(live.get())})
            return json.dumps(intent.apply(request[:500], path=path))
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)})
        except Exception as exc:  # a tool handler never raises
            return json.dumps({"ok": False, "error": f"z0live_lanes failed: {type(exc).__name__}"})
    return handle


def _jobs_module(root):
    """voice-adapter/jobs.py loaded by path (stdlib only), so the tool and `z0live job` share one runner."""
    key = "_z0live_plugin_jobs"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, Path(root) / "voice-adapter/jobs.py")
        if spec is None or spec.loader is None:
            raise ImportError("z0live jobs runner is missing")
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


def make_job(cfg):
    def handle(args: Dict[str, Any], **_kw: Any) -> str:
        try:
            jobs = _jobs_module(_path(cfg("z0live_repo") or ROOT))
            action = (args.get("action") or "list").strip()
            if action == "start":
                return json.dumps(jobs.start(
                    args.get("brief") or "", title=args.get("title") or "", engine=args.get("engine") or "kanban",
                    model=args.get("model") or "", provider=args.get("provider") or "", item=args.get("item") or "",
                    call=args.get("call") or "", cmd=args.get("cmd") or "", workspace=args.get("workspace") or "",
                    goal=args.get("goal") is not False, by="agent", bot=args.get("bot") or ""))
            if action in ("status", "stop"):
                if not args.get("id"):
                    return json.dumps({"ok": False, "error": f"{action} needs id"})
                return json.dumps(getattr(jobs, action)(args["id"]))
            if action == "list":
                return json.dumps({"ok": True, "jobs": jobs.list_jobs(bool(args.get("open_only")))})
            return json.dumps({"ok": False, "error": "action is start, status, list or stop"})
        except Exception as exc:  # a tool handler never raises
            return json.dumps({"ok": False, "error": f"z0live_job failed: {type(exc).__name__}"})
    return handle


def _ask_module(root):
    """voice-adapter/ask_bot.py loaded by path (stdlib only): the tool, `z0live ask` and the voice share one sender."""
    key = "_z0live_plugin_ask"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, Path(root) / "voice-adapter/ask_bot.py")
        if spec is None or spec.loader is None:
            raise ImportError("z0live ask_bot is missing")
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


def _profile_name() -> str:
    home = os.environ.get("HERMES_HOME") or ""
    return Path(home).name if "/profiles/" in home else "default"


def _active_profile() -> str:
    """The profile of the turn being built: Hermes' context-local home (one dashboard process serves every
    profile), else HERMES_HOME."""
    try:
        from hermes_constants import get_hermes_home  # Hermes' own; absent when the plugin runs outside Hermes
        home = Path(get_hermes_home())
        return home.name if home.parent.name == "profiles" else "default"
    except Exception:  # noqa: BLE001
        return _profile_name()


def _chat_notes_module(root):
    """voice-adapter/chat_notes.py loaded by path (stdlib only): the adapter writes the call record, this reads it."""
    key = "_z0live_plugin_chat_notes"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, Path(root) / "voice-adapter/chat_notes.py")
        if spec is None or spec.loader is None:
            raise ImportError("z0live chat_notes is missing")
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


def make_chat_note_hook(cfg):
    """pre_llm_call: the chat a voice call is bound to hears, once, that the call started, and once that it ended
    (with its summary path), as labelled turn context. Any other chat or profile gets nothing; never raises."""
    def hook(session_id: str = "", parent_session_id: str = "", **_kw: Any):
        try:
            notes = _chat_notes_module(_path(cfg("z0live_repo") or ROOT))
            base = _path(os.environ.get("Z0LIVE_CHAT_NOTES_DIR") or notes.DEFAULT_ROOT)
            text = notes.take(_active_profile(), str(session_id or ""), str(parent_session_id or ""), base=base)
        except Exception as exc:  # noqa: BLE001 - a hook never breaks a turn
            logger.debug("z0live chat note skipped: %s", type(exc).__name__)
            return None
        return {"context": text} if text else None
    return hook


def make_ask(cfg):
    def handle(args: Dict[str, Any], **_kw: Any) -> str:
        try:
            if _profile_name() == "guest":  # never: also gated by check_fn, this is the second lock
                return json.dumps({"ok": False, "error": "the <private:profile-name> profile cannot message other bots"})
            ask = _ask_module(_path(cfg("z0live_repo") or ROOT))
            return json.dumps(ask.ask(args.get("profile") or "", args.get("message") or "", call=args.get("call") or "",
                                      item=args.get("item") or "", by="agent", via="chat"))
        except Exception as exc:  # a tool handler never raises
            return json.dumps({"ok": False, "error": f"z0live_ask failed: {type(exc).__name__}"})
    return handle


PROGRESS_TOKEN_ENV = "Z0LIVE_PROGRESS_TOKEN"


def _secret(name):
    """Profile-scoped secret through Hermes (catalog rule 11); a bare os.environ read can see another profile's key."""
    from agent.secret_scope import get_secret
    return get_secret(name)
PROGRESS_PORT = 9168  # fallback: the single-adapter layout, or no readable voice route
VOICE_SLOTS_DIR = os.environ.get("Z0LIVE_VOICE_SLOTS_DIR", "~/.local/share/z0live/voice-slots")


def _progress_port() -> int:
    """The active voice slot's port from route.json (voice_slots.Slots), so progress follows a blue/green swap."""
    try:
        module = sys.modules.get("z0live_voice_slots")
        if module is None:  # registered before exec: voice_slots' dataclass looks itself up in sys.modules
            spec = importlib.util.spec_from_file_location("z0live_voice_slots", ROOT / "voice-adapter/voice_slots.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules["z0live_voice_slots"] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop("z0live_voice_slots", None)
                raise
        return module.Slots(_path(VOICE_SLOTS_DIR)).read().active
    except Exception:  # missing, unreadable or invalid route: the default slot
        return PROGRESS_PORT


def make_say(lines):
    def handle(args: Dict[str, Any], *, session_id: str = "", **_kw: Any) -> str:
        text = (args or {}).get("text")
        if not isinstance(text, str) or text not in lines:
            return json.dumps({"error": "Choose one of the stock progress lines"})
        token = _secret(PROGRESS_TOKEN_ENV)
        if not token or not session_id:
            return json.dumps({"error": "Voice progress is not configured for this Hermes session"})
        conn = HTTPConnection("127.0.0.1", _progress_port(), timeout=2)
        try:
            conn.request("POST", "/_z0live/progress", json.dumps({"session_id": session_id, "text": text}),
                         {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            with conn.getresponse() as response:
                if response.status == 204:
                    return json.dumps({"ok": True})
                if response.status == 409:
                    return json.dumps({"error": "No unique, ready live call for this Hermes session"})
                return json.dumps({"error": f"Voice adapter rejected progress (HTTP {response.status})"})
        except (OSError, HTTPException, ValueError):
            return json.dumps({"error": "Voice progress adapter unavailable"})
        finally:
            conn.close()
    return handle


GLOBE_TOKEN_ENV = "Z0LIVE_TOKEN"


def _globe_token(cfg):
    """Paired-device token: the profile secret, else the private token file. Never returned to the model."""
    token = (_secret(GLOBE_TOKEN_ENV) or "").strip()
    if token:
        return token
    try:
        return _path(cfg("device_token_file")).read_text().strip()
    except OSError:
        return ""


def make_globe(cfg):
    def handle(args: Dict[str, Any], **_kw: Any) -> str:
        try:
            args = args or {}
            action, action_args = args.get("action"), args.get("args") or {}
            if action is not None and (not isinstance(action, str) or not action.strip()):
                return json.dumps({"ok": False, "error": "action must be a display action name"})
            if not isinstance(action_args, dict):
                return json.dumps({"ok": False, "error": "args must be an object"})
            token = _globe_token(cfg)
            if not token:
                return json.dumps({"ok": False, "error": "no z0live device token for this profile"})
            displays = _desktop_module("displays")
            return json.dumps(displays.globe(action, action_args, token=token, base=cfg("broker_url")),
                              ensure_ascii=False)
        except Exception as exc:  # a tool handler never raises
            return json.dumps({"ok": False, "error": f"z0live_globe failed: {type(exc).__name__}"})
    return handle


GLOBE_SCHEMA = {
    "name": "z0live_globe",
    "description": ("Drive the God's Eye View globe the owner has open on his screen (the same display his z0live "
                    "voice call controls). Omit action to read the current view and the list of actions; otherwise "
                    "pass one listed action and its args, e.g. {action:'fly-to', args:{query:'Tokyo'}}. "
                    "Only an ok result means the globe changed; timeout means unknown."),
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "action": {"type": "string"}, "args": {"type": "object"}}},
}


STATUS_SCHEMA = {
    "name": "z0live_status",
    "description": ("Show the z0live voice stack on this machine: the voice engine the next call uses, whether a "
                    "second voice (Grok) joins, the model lanes per tier, whether the lane server is up, and a "
                    "summary of the latest call (when, how long, how often lanes, the guest and Hermes answered). "
                    "Read only."),
    "parameters": {"type": "object", "properties": {}},
}
CONFIGURE_SCHEMA = {
    "name": "z0live_configure",
    "description": ("Change z0live: the voice engine for the next call (gpt-live, grok, or the opt-in local engine), the second voice that "
                    "answers when called by name (grok or off), and/or the adapter's fast/medium/slow model tiers. "
                    "Models within each tier race. Set reset_tiers=true instead of tiers to restore defaults."),
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "engine": {"type": "string", "enum": sorted(ENGINES)},
        "guest": {"type": "string", "enum": list(GUESTS)},
        "reset_tiers": {"type": "boolean"},
        "tiers": {"type": "object", "additionalProperties": False, "properties": {
            tier: {"type": "array", "minItems": 1, "items": {
                "type": "object", "additionalProperties": False, "required": ["provider", "model"],
                "properties": {key: {"type": "string", "minLength": 1} for key in ("provider", "model")},
            }} for tier in TIERS
        }},
    }},
}
LANES_SCHEMA = {
    "name": "z0live_lanes",
    "description": ("The model lanes attached to the owner's conversation, one instant call; the voice call and the TV "
                    "conductor both read this layout. action=list shows it. add/remove/set change it: 'add 3 sol "
                    "lanes' -> action=add, model=sol, count=3. Models: haiku, sonnet, opus, sol (GPT 6.2 Sol), sr "
                    "(semantic router, free hosts), fable (worker only). Caps: 6 answer lanes per tier, 18 worker lanes per model, 30 in all; an error lists the valid choices. role: research (default; worker lanes, the "
                    "TV agents that work an ask for minutes), voice (answer lanes that race on every spoken request, "
                    "in the model's home tier: haiku fast, sonnet/sol medium, opus slow), or fast/medium/slow. "
                    "Without a count, remove drops all of that model from that role. Returns the new layout and a "
                    "one-line 'say' to repeat. Or pass the owner's words as request. request='board ...' edits the "
                    "desktop broker's helper board instead."),
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "action": {"type": "string", "enum": list(LAYOUT_ACTIONS)},
        "model": {"type": "string", "enum": ["haiku", "sonnet", "opus", "sol", "astra", "terra", "luna", "sr", "fable"]},
        "count": {"type": "integer", "minimum": 0, "maximum": 18},
        "role": {"type": "string", "enum": ["research", "voice", "fast", "medium", "slow"]},
        "request": {"type": "string"},
    }},
}
JOB_SCHEMA = {
    "name": "z0live_job",
    "description": ("Start and track a LONG job that must keep running after this call or turn (a hill climb, a sweep, a "
                    "build). action=start queues it on the Hermes kanban board (a worker agent runs it unattended) and "
                    "returns the receipt (task id); only say a job started if start returned ok with a receipt. "
                    "status/list fold the board into the request ledger and return the state (waiting, running, "
                    "done, blocked) and the result text. stop ends a job. Use for work, not for quick answers."),
    "parameters": {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
        "action": {"type": "string", "enum": ["start", "status", "list", "stop"]},
        "brief": {"type": "string", "description": "start: the full self-contained brief for the worker"},
        "title": {"type": "string"},
        "item": {"type": "string", "description": "start: the ledger item id this job answers, so a repeat is one job"},
        "call": {"type": "string", "description": "start: the call id, when no item exists yet"},
        "model": {"type": "string", "description": "start: pin the worker model (newest only; never ultrafast)"},
        "provider": {"type": "string"},
        "engine": {"type": "string", "enum": ["kanban", "pid"]},
        "cmd": {"type": "string", "description": "start with engine=pid: the shell command to run"},
        "workspace": {"type": "string", "description": "start: scratch | worktree | dir:<path>"},
        "goal": {"type": "boolean", "description": "start: keep the worker going until a judge agrees it is done (default true)"},
        "bot": {"type": "string", "description": ("start: hand the job to ANOTHER Hermes bot profile (\"@pc check the drive\" -> "
                                                  "bot=pc). That bot's gateway runs it with its own tools, outside this "
                                                  "sandbox, and the result comes back on status. Default: this profile.")},
        "id": {"type": "string", "description": "status/stop: the job id from start"},
        "open_only": {"type": "boolean"},
    }},
}
ASK_SCHEMA = {
    "name": "z0live_ask",
    "description": ("Message another of the owner's bot profiles and get its answer back, when he says \"ask @pc ...\", "
                    "\"ask the PC bot to ...\" or \"tell pc to ...\". The other bot runs the request with its own tools in "
                    "its own Hermes host (outside this sandbox) and replies; this returns {ok, answer, say, delivery, item}. "
                    "Only say the other bot answered if ok is true; repeat its answer as `say`. Write the message as a "
                    "self-contained request in the owner's words. Never put secrets in the message (it is refused). Waits up to "
                    "15 min for the reply."),
    "parameters": {"type": "object", "additionalProperties": False, "required": ["profile", "message"], "properties": {
        "profile": {"type": "string", "description": "the bot profile to ask, e.g. pc (an error lists the ones that can be asked)"},
        "message": {"type": "string", "description": "the request for that bot, self-contained"},
        "call": {"type": "string", "description": "the voice call id, when asked on a call"},
        "item": {"type": "string", "description": "an existing ledger item this ask answers"},
    }},
}


def _meal_module(root):
    """voice-adapter/meal_draft.py loaded by path (stdlib only)."""
    key = "_z0live_plugin_meal_draft"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, Path(root) / "voice-adapter/meal_draft.py")
        if spec is None or spec.loader is None:
            raise ImportError("z0live meal draft module is missing")
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


def make_meal(cfg):
    def handle(args: Dict[str, Any], **_kw: Any) -> str:
        try:
            meal = _meal_module(_path(cfg("z0live_repo") or ROOT))
            if (args.get("action") or "draft") == "flush":
                return json.dumps({"ok": True, **meal.flush()})
            return json.dumps(meal.log_meal(args.get("text") or "", args.get("meal") or ""))
        except Exception as exc:  # a tool handler never raises
            return json.dumps({"ok": False, "error": f"z0live_meal failed: {type(exc).__name__}"})
    return handle


MEAL_SCHEMA = {
    "name": "z0live_meal",
    "description": ("When the owner says \"log lunch: two eggs and toast\" or \"I had ...\", send his words to his meal app "
                    "as a DRAFT. Nothing is logged: the app parses the words on the phone and he confirms with one tap. "
                    "Pass his words as `text` unchanged (no kcal, no guesses) and `meal` only if he named it. "
                    "Say the returned `say`; only say it reached the phone if `delivered` is true."),
    "parameters": {"type": "object", "additionalProperties": False, "properties": {
        "text": {"type": "string", "description": "what he ate, in his own words"},
        "meal": {"type": "string", "enum": ["breakfast", "lunch", "dinner", "snack"]},
        "action": {"type": "string", "enum": ["draft", "flush"], "description": "flush re-sends drafts the phone missed"},
    }},
}


def register(ctx) -> None:
    """Register tools and the helper-board command with Hermes."""
    def cfg(key: str) -> str:
        return ctx.get_config(key, default=DEFAULTS[key])

    def installed() -> bool:
        return _path(cfg("lanes_file")).is_file() or _path(cfg("traces_dir")).is_dir()

    def can_configure() -> bool:
        return installed() and (_path(cfg("z0live_repo") or ROOT) / "bin/z0live").is_file()

    def not_worker() -> bool:
        # TV conductor workers run `hermes chat` in this profile; they must not edit the pool they run in.
        return os.environ.get("Z0LIVE_LANE_WORKER") != "1"

    lanes_tool = make_lanes(cfg, installed)

    def lanes_command(raw_args: str = "", invocation: Any = None) -> str:
        result = json.loads(lanes_tool({"request": raw_args}))
        return result.get("say") or result.get("error") or json.dumps(result)

    ctx.register_tool(name="z0live_status", toolset=TOOLSET, schema=STATUS_SCHEMA, handler=make_status(cfg),
                      check_fn=installed, description="z0live voice stack status (read only)", emoji="🎙️")
    ctx.register_tool(name="z0live_configure", toolset=TOOLSET, schema=CONFIGURE_SCHEMA, handler=make_configure(cfg),
                      check_fn=lambda: can_configure() and not_worker(), description="Pick the z0live engine, second voice and model tiers",
                      emoji="🎛️")
    ctx.register_tool(name="z0live_lanes", toolset=TOOLSET, schema=LANES_SCHEMA, handler=lanes_tool,
                      check_fn=lambda: installed() and not_worker(), description="Show or change the lanes attached to the conversation", emoji="🎚️")
    ctx.register_tool(name="z0live_job", toolset=TOOLSET, schema=JOB_SCHEMA, handler=make_job(cfg),
                      check_fn=lambda: installed() and (_path(cfg("z0live_repo") or ROOT) / "voice-adapter/jobs.py").is_file(),
                      description="Start, track and stop long z0live jobs on the Hermes kanban board", emoji="🧗")
    ctx.register_tool(name="z0live_ask", toolset=TOOLSET, schema=ASK_SCHEMA, handler=make_ask(cfg),
                      check_fn=lambda: installed() and _profile_name() != "guest" and not_worker()
                      and (_path(cfg("z0live_repo") or ROOT) / "voice-adapter/ask_bot.py").is_file(),
                      description="Ask another bot profile (ask @pc ...) and bring its answer back", emoji="📨")
    ctx.register_tool(name="z0live_globe", toolset=TOOLSET, schema=GLOBE_SCHEMA, handler=make_globe(cfg),
                      check_fn=lambda: installed() and bool(_globe_token(cfg)),
                      description="Move the owner's God's Eye View globe display", emoji="🌐")
    ctx.register_tool(name="z0live_meal", toolset=TOOLSET, schema=MEAL_SCHEMA, handler=make_meal(cfg),
                      check_fn=lambda: installed() and not_worker()
                      and (_path(cfg("z0live_repo") or ROOT) / "voice-adapter/meal_draft.py").is_file(),
                      description="Send a spoken meal to the meal app as a draft for one-tap confirm", emoji="🍽️")
    lines = _read_json(ROOT / "voice-adapter/progress_lines.json") or []
    ctx.register_tool(name="z0live_say", toolset=TOOLSET, handler=make_say(lines),
                      check_fn=lambda: bool(lines and _secret(PROGRESS_TOKEN_ENV)),
                      schema={"name": "z0live_say",
                              "description": "Send a stock progress line to the live call for this Hermes session. "
                                             "Use during work, not for the final answer.",
                              "parameters": {"type": "object", "additionalProperties": False, "required": ["text"],
                                             "properties": {"text": {"type": "string", "enum": lines}}}},
                      description="Speak a progress line in the linked live call", emoji="🎙️")
    ctx.register_command("z0live-lanes", handler=lanes_command,
                         description="Show or change the conversation's lanes ('add 2 sol lanes'); 'board ...' for the "
                                     "desktop helper board",
                         args_hint="[add 2 sol lanes | drop the opus lanes | board gimme 2 fast lanes]")
    if hasattr(ctx, "register_hook"):
        ctx.register_hook("pre_llm_call", make_chat_note_hook(cfg))
