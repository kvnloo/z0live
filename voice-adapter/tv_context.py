"""What Kevin's TV shows right now, as a few plain lines for the voice lanes (N160, 11-25).

On the 11-25 call the fast lane said "I can't see your screen" three times while the z0 lanes app was on his TV: no
lane knew what the TV showed. The TV server (atlas-engine apps/z0live-tv/serve.py, :8793) already publishes it:

    GET /api/now                         {show: {view, args}, title, until, server_now, call}
    GET /api/view?name=<view>&textimg=0  the view's display list; its text items are the words on screen

text(base, timeout) -> str   "On the TV now: ..." or "" when the server does not answer in time. Cached 5 s, so a burst
of asks costs one fetch. Stdlib only, read-only; never raises.
"""
import json
import re
import threading
import time
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8793"
TTL = 5.0
_TICK = re.compile(r"^[-+]?\d{1,2}(:\d{2})?[HM]?$|^now$|^-?\d+[hms]$|^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d", re.I)
VIEWS = {
    "home": "home view: a constellation of today's agent work; each bubble is a workstream, each dot one chat (bigger = "
            "more tool calls), green pulsing = working now, blue dots around 'now' = Kevin's asks with their lanes",
    "factory": "factory view: every bot's chats on one event trace (bar = one chat), projects, where agent time went, "
               "and a ranked list of dropped work to resurface",
    "ask": "ask view: the page for Kevin's latest ask, its lanes and their answer cards",
    "product": "product view: workstream swimlanes and kanban",
    "retro": "retro view: time by activity, sinks, requirements vs what was built",
    "timeline": "timeline view: the day's events on a time axis",
    "artifact": "artifact view: one built artifact full screen",
    "lineage": "lineage view: a session's compression lineage",
    "research": "research view: lane latency and planner measurements",
}
_cache = {"t": 0.0, "base": None, "text": ""}
_lock = threading.Lock()


def _get(url, timeout):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def words(display_list, limit=600):
    """The words a person reads on the view, biggest type first, without clock ticks or repeats."""
    seen, found = set(), []
    for i, it in enumerate(display_list.get("items") or []):
        if it.get("k") != "text":
            continue
        s = " ".join(str(it.get("s") or "").split())
        if s and not _TICK.match(s) and s.lower() not in seen:
            seen.add(s.lower())
            found.append((-(it.get("px") or 0), i, s))
    out, n = [], 0
    for _, _, s in sorted(found)[:50]:
        if n + len(s) > limit:
            break
        out.append(s)
        n += len(s) + 3
    return " | ".join(out)


def describe(now, screen=""):
    show = now.get("show") or {}
    view = show.get("view") or "home"
    lines = [f"On the TV now (Kevin's 85-inch TV, z0 lanes app): the {VIEWS.get(view, view + ' view')}."]
    if now.get("title"):
        lines.append(f"It was put up for: \"{str(now['title'])[:120]}\".")
    if screen:
        lines.append("Words on screen (largest first): " + screen)
    return "\n".join(lines)


def fetch(base=BASE, timeout=1.0):
    now = _get(base + "/api/now", timeout)
    show = now.get("show") or {}
    view = show.get("view") or "home"
    q = urllib.parse.urlencode({"name": view, "textimg": "0",
                                **{k: str(v)[:80] for k, v in (show.get("args") or {}).items() if k != "ask"}})
    try:
        screen = words(_get(f"{base}/api/view?{q}", timeout))
    except Exception:  # noqa: BLE001 - the view name alone still helps
        screen = ""
    return describe(now, screen)


def text(base=BASE, timeout=1.0):
    """Cached TV description; "" when the TV server is down or slow (the lanes then simply don't get the block)."""
    with _lock:
        if _cache["base"] == base and time.monotonic() - _cache["t"] < TTL:
            return _cache["text"]
    try:
        out = fetch(base, timeout)
    except Exception:  # noqa: BLE001
        out = ""
    with _lock:
        _cache.update(t=time.monotonic(), base=base, text=out)
    return out
