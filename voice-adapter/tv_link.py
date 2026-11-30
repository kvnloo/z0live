"""The voice adapter's line to the owner's TV server (z0live-tv serve.py): what it shows, and one remote press.

screen() never waits on the network: it returns the last cached Screen (a cold cache has the TV's known page
order) and refreshes in a background thread. press(act) is one loopback GET /api/tvact; the TV app picks the act up on
its next /api/now poll (1 s) and switches.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

from tv_intent import Screen

TV_URL = os.environ.get("Z0LIVE_TV_URL", "http://127.0.0.1:8793")
if "unittest" in sys.modules and os.environ.get("Z0LIVE_ALLOW_REAL_TV") != "1":
    TV_URL = "http://127.0.0.1:9"  # a test run never presses the owner's real TV (port 9: refused at once)
# The TV's page order on 11-30 (its numbered tabs); replaced by the server's own catalog on the first refresh.
CATALOG = ("home", "ephemeral", "factory", "taste", "ask", "product", "retro", "timeline", "artifact", "lineage",
           "research", "needs", "finding", "stats")
SCREEN_MAX_AGE = 5.0  # the current view's words
PAGES_MAX_AGE = 120.0  # every page's words: a page's look changes slowly, and a cold view build costs ~1 s

_cache = {"screen": Screen(view="home", catalog=CATALOG), "at": float("-inf"), "pages_at": float("-inf"),
          "busy": False}
_lock = threading.Lock()


def _get(path: str, timeout: float):
    with urllib.request.urlopen(TV_URL + path, timeout=timeout) as r:
        return json.loads(r.read())


def _words(display_list: dict) -> tuple[str, ...]:
    return tuple(" ".join(str(i.get("s", "")).split()) for i in display_list.get("items", ())
                 if i.get("k") == "text" and str(i.get("s", "")).strip())


def _view(name: str, args: dict, timeout: float) -> dict:
    return _get("/api/view?" + urllib.parse.urlencode({"name": name, **args}), timeout)


def refresh(timeout: float = 3.0) -> Screen:
    """Read the TV server now (blocking; the background thread's job). Keeps the old cache on any failure."""
    old = _cache["screen"]
    show = (_get("/api/now", timeout) or {}).get("show") or {}
    view = str(show.get("view") or "home")
    dl = _view(view, show.get("args") or {}, timeout)
    catalog = tuple(str(c) for c in dl.get("catalog") or ()) or old.catalog
    pages = dict(old.pages)
    pages[view] = _words(dl)
    if time.monotonic() - _cache["pages_at"] > PAGES_MAX_AGE:
        for name in catalog:
            if name != view:
                try:
                    pages[name] = _words(_view(name, {}, timeout))
                except Exception:  # noqa: BLE001 - one broken page never empties the rest
                    pass
        _cache["pages_at"] = time.monotonic()
    screen = Screen(view=view, catalog=catalog, words=pages[view], pages=pages)
    _cache.update(screen=screen, at=time.monotonic())
    return screen


def screen() -> Screen:
    """The cached TV screen, right now; a stale cache refreshes in the background."""
    with _lock:
        stale = time.monotonic() - _cache["at"] > SCREEN_MAX_AGE and not _cache["busy"]
        if stale:
            _cache["busy"] = True
    if stale:
        def run():
            try:
                refresh()
            except Exception:  # noqa: BLE001 - the TV server is optional
                _cache["at"] = time.monotonic()  # back off a full SCREEN_MAX_AGE before the next try
            finally:
                _cache["busy"] = False
        threading.Thread(target=run, name="tv-screen", daemon=True).start()
    return _cache["screen"]


def press(act: str, timeout: float = 0.8) -> dict:
    """One remote press on the TV: {"ok", "seq", "ms"} or {"ok": False, "error", "ms"}."""
    began = time.monotonic()
    try:
        out = _get("/api/tvact?" + urllib.parse.urlencode({"act": act}), timeout)
        ok = bool(out.get("seq")) and out.get("act") == act
        return {"ok": ok, "seq": out.get("seq"), "ms": round((time.monotonic() - began) * 1000, 1),
                **({} if ok else {"error": str(out.get("error") or "unexpected answer")[:200]})}
    except Exception as exc:  # noqa: BLE001 - an HTTP 400 (unknown act), a refused connection or a timeout
        if hasattr(exc, "close"):
            exc.close()  # an HTTPError holds the response open
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200],
                "ms": round((time.monotonic() - began) * 1000, 1)}
