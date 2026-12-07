"""Phone actions catalog: the z0-phone-controls control plane as seen from z0live.

The phone owns the truth (``content://com.z0.phoneutils.control`` ``schemas``, catalog
VERSION 1); this module mirrors it so the desktop router can recognise a phone action
from a voice line without a round trip, build a typed call, and gate it the same way
the phone will:

* ``lane``: ``background`` actions never take display 0; ``foreground`` ones run only when
  the owner voiced them (``foreground=True``) or the phone's focus guard says he's idle.
* ``confirm``: consequential actions (tapping, typing into a field, sending a reply)
  come back ``confirm_required`` until the owner says yes.

``match(text)`` is deterministic and offline: a short regex table, no model call.
``check_device_catalog`` detects drift against the phone's live export.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

VERSION = 1
AUTHORITY = "com.z0.phoneutils.control"


@dataclass(frozen=True)
class PhoneAction:
    name: str
    lane: str  # "background" | "foreground"
    params: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    confirm: bool = False
    summary: str = ""


def _a(name, lane, params=(), required=(), confirm=False, summary=""):
    return PhoneAction(name, lane, tuple(params), tuple(required), confirm, summary)


ACTIONS: dict[str, PhoneAction] = {a.name: a for a in (
    # app & navigation
    _a("open_app", "foreground", ("name", "display"), ("name",), summary="Open an app by name."),
    _a("switch_app", "foreground", ("name",), summary="Switch to the previous or named recent app."),
    _a("go_home", "foreground", summary="Home screen."),
    _a("go_back", "foreground", summary="Back."),
    _a("recents", "foreground", summary="Recent apps."),
    _a("split_screen", "foreground", ("name",), summary="Put an app beside the current one."),
    # UI (accessibility)
    _a("ui_tree_summary", "background", ("limit",), summary="Compact semantic tree of the screen."),
    _a("read_screen", "background", ("max_chars",), summary="Visible text, top to bottom."),
    _a("tap_node", "foreground", ("query", "by", "occurrence", "long_press", "confirm"), ("query",), confirm=True,
       summary="Tap a control by text, description or id."),
    _a("scroll", "foreground", ("direction",), ("direction",), summary="Scroll up/down/left/right."),
    _a("voice_type_focused", "foreground", ("text", "submit", "confirm"), ("text",), confirm=True,
       summary="Type into the focused field."),
    # notifications
    _a("list_notifications", "background", ("limit", "app"), summary="Current notifications."),
    _a("reply_notification", "background", ("key", "text", "confirm"), ("key", "text"), confirm=True, summary="Inline reply."),
    _a("dismiss_notification", "background", ("key",), ("key",), summary="Dismiss one notification."),
    # system
    _a("toggle_sleep_mode", "foreground", ("enabled",), summary="Sleep mode on/off (shows the translucent overlay)."),
    _a("set_volume", "background", ("level", "stream"), ("level",), summary="Volume 0-100."),
    _a("media_control", "background", ("action",), ("action",), summary="play/pause/next/prev."),
    _a("set_brightness", "background", ("level",), ("level",), summary="Brightness 0-100."),
    _a("toggle_dnd", "background", ("enabled",), summary="Do Not Disturb."),
    _a("clipboard_get_set", "background", ("op", "text"), ("op",), summary="Read or set the clipboard."),
    _a("capture_screenshot_to_z0", "background", ("display",), summary="Screenshot to z0."),
)}

_ON = r"(?P<on>on|enable|start)"
_OFF = r"(?P<off>off|disable|stop)"
_NUM = r"(?P<level>\d{1,3})\s*(?:%|percent)?"


def _media(m):
    word = (m["action"] or m["bare"]).lower()
    return {"action": "play" if word == "resume" else word}


# (regex, action, args-builder). First match wins; ordered specific -> general.
_RULES: list[tuple[re.Pattern[str], str, Any]] = [(re.compile(p, re.I), n, f) for p, n, f in (
    (r"\b(?:put|open)\s+(?P<name>[\w .'-]{2,40}?)\s+(?:in |on )?(?:split[- ]screen|side by side|beside)", "split_screen",
     lambda m: {"name": m["name"].strip()}),
    (r"\bsplit[- ]screen\b(?:\s+with\s+(?P<name>[\w .'-]{2,40}))?", "split_screen",
     lambda m: {"name": m["name"].strip()} if m["name"] else {}),
    (r"\b(?:go\s+)?home\s*screen\b|\bgo\s+home\b", "go_home", lambda m: {}),
    (r"\bgo\s+back\b|^\s*back\s*$", "go_back", lambda m: {}),
    (r"\brecent\s*apps\b|\brecents\b", "recents", lambda m: {}),
    (r"\bswitch\s+(?:back\s+)?(?:to\s+)?(?P<name>[\w .'-]{2,40})?\s*$", "switch_app",
     lambda m: {"name": m["name"].strip()} if m["name"] and m["name"].strip().lower() not in ("app", "apps", "back") else {}),
    (r"\b(?:open|launch|start)\s+(?:the\s+)?(?P<name>[\w .'-]{2,40}?)(?:\s+app)?\s*$", "open_app",
     lambda m: {"name": m["name"].strip()}),
    (r"\bwhat'?s\s+on\s+(?:my\s+|the\s+)?screen\b|\bread\s+(?:me\s+)?(?:the\s+)?screen\b", "read_screen", lambda m: {}),
    (r"\b(?:tap|press|click)\s+(?:on\s+)?(?:the\s+)?(?P<text>[\w .'-]{1,60}?)(?:\s+button)?\s*$", "tap_node",
     lambda m: {"query": m["text"].strip()}),
    (r"\bscroll\s+(?P<dir>up|down|left|right)\b", "scroll", lambda m: {"direction": m["dir"].lower()}),
    (r"\b(?:type|enter|write)\s+(?P<text>.{1,500})$", "voice_type_focused", lambda m: {"text": m["text"].strip()}),
    (r"\b(?:read|list|show|any)\s+(?:my\s+)?notifications?\b", "list_notifications", lambda m: {}),
    (r"\b(?:clear|dismiss)\s+(?:that|the|this)\s+notification\b", "dismiss_notification", lambda m: {}),
    (r"\bsleep\s+mode\s+" + _ON, "toggle_sleep_mode", lambda m: {"enabled": True}),
    (r"\bsleep\s+mode\s+" + _OFF, "toggle_sleep_mode", lambda m: {"enabled": False}),
    (r"\b(?:alarm\s+)?volume\s+(?:to\s+)?" + _NUM, "set_volume",
     lambda m: {"level": int(m["level"]), **({"stream": "alarm"} if "alarm" in m[0].lower() else {})}),
    (r"\bbrightness\s+(?:to\s+)?" + _NUM, "set_brightness", lambda m: {"level": int(m["level"])}),
    (r"\b(?:do not disturb|dnd)\s+" + _ON, "toggle_dnd", lambda m: {"enabled": True}),
    (r"\b(?:do not disturb|dnd)\s+" + _OFF, "toggle_dnd", lambda m: {"enabled": False}),
    (r"\b(?P<action>pause|play|resume)\s+(?:the\s+)?(?:music|song|media|track|podcast)\b|^\s*(?P<bare>pause|play|resume)\s*$",
     "media_control", _media),
    (r"\b(?P<action>next|previous|prev|skip)\s+(?:the\s+)?(?:song|track)\b", "media_control",
     lambda m: {"action": {"skip": "next", "previous": "prev"}.get(m["action"].lower(), m["action"].lower())}),
    (r"\b(?:what'?s\s+(?:on|in)\s+(?:my\s+|the\s+)?clipboard|read\s+(?:my\s+|the\s+)?clipboard)\b", "clipboard_get_set",
     lambda m: {"op": "get"}),
    (r"\bcopy\s+(?P<text>.{1,500})\s+to\s+(?:my\s+|the\s+)?clipboard\b", "clipboard_get_set",
     lambda m: {"op": "set", "text": m["text"].strip()}),
    (r"\b(?:take\s+a\s+)?screenshot\b|\bscreen\s*shot\b|\bcapture\s+(?:my\s+|the\s+)?screen\b", "capture_screenshot_to_z0",
     lambda m: {}),
)]


@dataclass
class PhoneCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    lane: str = "background"
    confirm: bool = False

    def as_tool_call(self) -> dict[str, Any]:
        return {"name": self.name, "arguments": json.dumps(self.args, separators=(",", ":"))}


def match(text: str, *, voiced: bool = True) -> PhoneCall | None:
    """Voice line -> typed phone call, or None. A voiced line marks foreground intent."""
    line = (text or "").strip().rstrip(".!?")
    if not line or len(line) > 600:
        return None
    for rx, name, build in _RULES:
        m = rx.search(line)
        if not m:
            continue
        if name == "dismiss_notification":
            return None  # needs a key from list_notifications first; let the agent resolve it
        args = build(m)
        action = ACTIONS[name]
        if any(r not in args for r in action.required):
            continue
        if action.lane == "foreground" and voiced:
            args["foreground"] = True
        return PhoneCall(name, args, action.lane, action.confirm)
    return None


def validate(name: str, args: dict[str, Any]) -> list[str]:
    """Client-side mirror of the phone's strict validation; the phone re-checks everything."""
    action = ACTIONS.get(name)
    if action is None:
        return [f"unknown phone action {name!r}"]
    errs = [f"missing {r}" for r in action.required if r not in args]
    allowed = set(action.params) | ({"foreground"} if action.lane == "foreground" else set())
    errs += [f"unexpected {k}" for k in args if k not in allowed]
    if "level" in args and not (isinstance(args["level"], int) and 0 <= args["level"] <= 100):
        errs.append("level must be 0-100")
    # z0.zero-kb.v1: display 0 is never agent-selectable; omit `display` for the owner's screen lane.
    if "display" in args and not (isinstance(args["display"], int) and not isinstance(args["display"], bool)
                                  and 1 <= args["display"] <= 1000):
        errs.append("display must be >= 1 (omit it for the main screen)")
    if name == "scroll" and args.get("direction") not in ("up", "down", "left", "right"):
        errs.append("direction must be up/down/left/right")
    if name == "media_control" and args.get("action") not in ("play", "pause", "play_pause", "next", "prev", "stop"):
        errs.append("action must be play/pause/play_pause/next/prev/stop")
    if name == "clipboard_get_set" and args.get("op") not in ("get", "set"):
        errs.append("op must be get/set")
    return errs


def check_device_catalog(schemas_json: str | dict) -> list[str]:
    """Drift check against the phone's live ``schemas`` export (names, lanes, required params)."""
    data = json.loads(schemas_json) if isinstance(schemas_json, str) else schemas_json
    problems = []
    if data.get("version") != VERSION:
        problems.append(f"catalog version {data.get('version')} != {VERSION}")
    device = {t["name"]: t for t in data.get("tools", [])}
    for name, action in ACTIONS.items():
        tool = device.get(name)
        if tool is None:
            problems.append(f"phone lacks {name}")
            continue
        req = set(tool.get("parameters", {}).get("required", []))
        if req != set(action.required):
            problems.append(f"{name} required {sorted(req)} != {sorted(action.required)}")
        display = tool.get("parameters", {}).get("properties", {}).get("display")
        if display is not None and display.get("minimum") != 1:
            problems.append(f"{name} display minimum {display.get('minimum')} != 1 (z0.zero-kb.v1)")
        lane = tool.get("x-z0-lane")
        if lane and lane.lower() != action.lane:
            problems.append(f"{name} lane {lane} != {action.lane}")
    return problems
