"""Cross-surface attention sync ("Cast / Follow Me").

One in-memory router for what the owner is looking at on each surface: Elements on the phone,
the Ripple Desk on the big screen, Taku, or the bare phone. Surfaces publish their focus; a
cast moves one surface's focus onto another; subscribers get both over SSE (or a long poll)
the moment they happen. The live voice reads the freshest focus, so "what's wrong with this?"
is grounded without the owner naming a project, and "throw this on Ripple" / "send this to my
phone" become casts instead of Hermes work.

Canonical attention state (every field but `surface` is optional on input; the broker stamps
`updated_at` and `actor` itself so a client can neither backdate nor impersonate):

    {surface: "elements"|"ripple"|"taku"|"phone", thread_id?, pr_url?, repo?, artifact_url?,
     board?, title?, updated_at, actor}

State is memory only: a broker restart forgets focus until a surface publishes again.
See docs/SURFACE-SYNC.md for the wire protocol.
"""

from __future__ import annotations

import collections
import os
import re
import threading
import time

SURFACES = ("elements", "ripple", "taku", "phone")
# A focus older than this is not "what he is looking at" any more.
FOCUS_TTL = float(os.environ.get("Z0LIVE_SURFACE_TTL_SECONDS", "1800"))
HISTORY = 256
WAIT_MAX = 30.0

THREAD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.-]{0,199}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
BOARD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:.-]{0,127}$")
URL = re.compile(r"^https?://[^\s<>\"'\\]{1,1990}$")
PR_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)(?:[/?#][^\s]*)?$")
FIELDS = ("thread_id", "pr_url", "repo", "artifact_url", "board", "title")
NAMES = {"elements": "Elements on his phone", "ripple": "the Ripple Desk on the big screen",
         "taku": "Taku", "phone": "his phone"}

# Spoken cast commands. "this"/"it"/"that" refer to the focus he is looking at right now.
_THIS = r"(?:this|that|it|these|the (?:pr|diff|thread|board|page|artifact))"
TO_RIPPLE = re.compile(
    r"\b(?:throw|put|cast|send|show|move|push|toss|fling|pop)\b.{0,24}?\b" + _THIS +
    r"\b.{0,12}?\b(?:on|onto|to|up on)\s+(?:the\s+|my\s+)?(?:ripple|big screen|desk|tv|monitor|display|wall)\b",
    re.I)
TO_PHONE = re.compile(
    r"\b(?:send|throw|put|cast|move|push|pull|toss|bring)\b.{0,24}?\b" + _THIS +
    r"\b.{0,12}?\b(?:on|onto|to|back to|down to)\s+(?:the\s+|my\s+)?(?:phone|elements|mobile)\b"
    r"|\bpull\s+" + _THIS + r"\s+(?:to|onto)\s+(?:the\s+|my\s+)?phone\b",
    re.I)


class SurfaceError(ValueError):
    pass


def clean_state(body, surface=None):
    """Validate one attention state from a client. Unknown keys are refused, not dropped."""
    if not isinstance(body, dict):
        raise SurfaceError("focus must be an object")
    extra = set(body) - {"surface", "updated_at", "actor", *FIELDS}
    if extra:
        raise SurfaceError("unknown focus fields: " + ", ".join(sorted(extra))[:120])
    surface = surface or body.get("surface")
    if surface not in SURFACES:
        raise SurfaceError("surface must be one of " + ", ".join(SURFACES))
    state = {"surface": surface}
    checks = {"thread_id": THREAD, "repo": REPO, "board": BOARD, "artifact_url": URL}
    for key in FIELDS:
        value = body.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise SurfaceError(key + " must be a string")
        value = value.strip()
        if key == "title":
            state[key] = " ".join(value.split())[:200]
            continue
        if key == "pr_url":
            match = PR_URL.fullmatch(value)
            if not match:
                raise SurfaceError("pr_url must be https://github.com/<owner>/<repo>/pull/<n>")
            state.setdefault("repo", match.group(1))
        elif not checks[key].fullmatch(value):
            raise SurfaceError("invalid " + key)
        state[key] = value
    return state


def describe(state, now=None):
    """One plain sentence about a focus, for the voice model and for spoken read-backs."""
    if not state:
        return ""
    parts = []
    if state.get("pr_url"):
        match = PR_URL.fullmatch(state["pr_url"])
        parts.append(f"pull request #{match.group(2)} in {match.group(1)} ({state['pr_url']})"
                     if match else state["pr_url"])
    elif state.get("repo"):
        parts.append("the repo " + state["repo"])
    if state.get("thread_id"):
        parts.append("thread " + state["thread_id"])
    if state.get("board"):
        parts.append("board " + state["board"])
    if state.get("artifact_url"):
        parts.append("artifact " + state["artifact_url"])
    what = ", ".join(parts) or "nothing specific"
    if state.get("title"):
        what = f"\u201c{state['title']}\u201d: " + what
    age = ""
    if now is not None and state.get("updated_at"):
        seconds = max(0, int(now - state["updated_at"]))
        age = f" (focused {seconds} s ago)" if seconds < 120 else f" (focused {seconds // 60} min ago)"
    return f"{NAMES.get(state['surface'], state['surface'])} shows {what}{age}"


def voice_cast(text):
    """Target surface for a spoken cast command, or None. Phone wins over Ripple when both match."""
    if not isinstance(text, str) or len(text) > 400:
        return None
    if TO_PHONE.search(text):
        return "elements"
    if TO_RIPPLE.search(text):
        return "ripple"
    return None


class SurfaceSync:
    def __init__(self, clock=time.time, ttl=None, on_change=None):
        self.clock = clock
        self.ttl = FOCUS_TTL if ttl is None else ttl
        self.cond = threading.Condition()
        self.version = 0
        self.focus: dict[str, dict] = {}
        self.order: dict[str, int] = {}
        self.events: collections.deque = collections.deque(maxlen=HISTORY)
        self.on_change = on_change

    # ----- writers ------------------------------------------------------------------------------
    def set_focus(self, actor, body):
        state = clean_state(body)
        return {"ok": True, **self._emit("focus", state, actor)}

    def cast(self, actor, body):
        """Move a focus onto `target`. The state is the body's `state`, else the `from` surface's
        focus, else the freshest focus on any other surface."""
        if not isinstance(body, dict) or set(body) - {"target", "state", "from"}:
            raise SurfaceError("cast takes target and optional state or from")
        target = body.get("target")
        if target not in SURFACES:
            raise SurfaceError("target must be one of " + ", ".join(SURFACES))
        if body.get("state") is not None:
            raw = body["state"]
            if not isinstance(raw, dict):
                raise SurfaceError("state must be an object")
            # The state's own surface is where it came from (default: the phone that sent it).
            source = clean_state(raw, surface=raw.get("surface") or "phone")
        else:
            origin = body.get("from")
            if origin is not None and origin not in SURFACES:
                raise SurfaceError("from must be one of " + ", ".join(SURFACES))
            source = self.current(exclude=target) if origin is None else self.get_one(origin)
            if not source:
                raise LookupError("no focus to cast")
        state = {k: v for k, v in source.items() if k in FIELDS}
        if not any(k in state for k in ("thread_id", "pr_url", "repo", "artifact_url", "board")):
            raise SurfaceError("nothing to cast: the focus names no thread, PR, repo, artifact or board")
        state["surface"] = target
        return {"ok": True, "from": source["surface"], **self._emit("cast", state, actor, origin=source["surface"])}

    def _emit(self, kind, state, actor, origin=None):
        with self.cond:
            self.version += 1
            stamped = {**state, "updated_at": round(self.clock(), 3), "actor": str(actor)[:100]}
            self.focus[stamped["surface"]] = stamped
            self.order[stamped["surface"]] = self.version  # ms-rounded updated_at can tie; write order breaks it
            event = {"id": self.version, "kind": kind, "target": stamped["surface"], "state": stamped,
                     **({"from": origin} if origin else {})}
            self.events.append(event)
            self.cond.notify_all()
        if self.on_change is not None:
            try:
                self.on_change(event)
            except Exception:  # noqa: BLE001 - a voice push must never fail a surface write
                pass
        return {"version": event["id"], "state": stamped}

    # ----- readers ------------------------------------------------------------------------------
    def _fresh(self, state, now):
        return state if state and now - state["updated_at"] <= self.ttl else None

    def get_one(self, surface):
        with self.cond:
            return self._fresh(self.focus.get(surface), self.clock())

    def current(self, exclude=None):
        """The freshest focus on any surface (what he looked at last), or None."""
        with self.cond:
            now = self.clock()
            live = [s for name, s in self.focus.items() if name != exclude and self._fresh(s, now)]
            return max(live, key=self._recency) if live else None

    def _recency(self, state):
        """Sort key, newest last: broker stamp, then write order (caller holds self.cond)."""
        return state["updated_at"], self.order.get(state["surface"], 0)

    def snapshot(self, surface=None):
        with self.cond:
            now = self.clock()
            focus = {k: v for k, v in self.focus.items() if self._fresh(v, now)}
            version = self.version
            current = max(focus.values(), key=self._recency) if focus else None
        if surface is not None:
            if surface not in SURFACES:
                raise SurfaceError("surface must be one of " + ", ".join(SURFACES))
            return {"version": version, "surface": surface, "focus": focus.get(surface)}
        return {"version": version, "focus": focus, "current": current}

    def wait(self, after, timeout=0.0, target=None):
        """Events newer than `after` (optionally only those landing on `target`), waiting up to
        `timeout` seconds for the first one. Returns (events, version, gap): gap is True when
        `after` fell out of the history window and the caller should re-read the snapshot."""
        if not isinstance(after, int) or after < 0:
            raise SurfaceError("after must be an integer >= 0")
        deadline = time.monotonic() + max(0.0, min(float(timeout), WAIT_MAX))
        with self.cond:
            while True:
                events = [e for e in self.events if e["id"] > after
                          and (target is None or e["target"] == target)]
                oldest = self.events[0]["id"] if self.events else self.version + 1
                gap = after + 1 < oldest and after < self.version
                left = deadline - time.monotonic()
                if events or gap or left <= 0:
                    return events, self.version, gap
                self.cond.wait(left)

    def long_poll(self, surface=None, after=None, wait=0.0):
        if after is None:
            return self.snapshot(surface)
        events, version, gap = self.wait(after, wait, surface)
        return {**self.snapshot(surface), "version": version, "events": events, "gap": gap}

    # ----- voice --------------------------------------------------------------------------------
    def context_line(self):
        """Grounding for the live voice: what is on screen now. Empty when nothing is fresh."""
        state = self.current()
        if not state:
            return ""
        return ("- On screen now: " + describe(state, self.clock()) + ". When the user says \"this\", "
                "\"it\" or asks about something without naming a project, thread or PR, he means this; "
                "include it in any delegation.")

    def voice_command(self, actor, text):
        """Run a spoken cast. Returns (spoken_reply, result) or None when the text is not a cast."""
        target = voice_cast(text)
        if not target:
            return None
        try:
            result = self.cast(actor, {"target": target})
        except LookupError:
            return "There's nothing on your screens I can move yet.", {"ok": False, "status": "no_focus"}
        except SurfaceError as exc:
            return "I couldn't move that: " + str(exc) + ".", {"ok": False, "status": "invalid"}
        where = "Ripple" if target == "ripple" else "your phone"
        return f"On {where} now.", result


def of(store):
    """The store's SurfaceSync, or None (test doubles and older stores have none)."""
    surfaces = getattr(store, "__dict__", {}).get("surfaces")
    return surfaces if isinstance(surfaces, SurfaceSync) else None


def focus_line(store):
    surfaces = of(store)
    return surfaces.context_line() if surfaces else ""


def push_to_calls(store, event):
    """Mid-call focus changes reach every open live call as silent context, so Follow Me keeps
    following after the call started."""
    live = getattr(store, "_live", None)
    if live is None:
        return 0
    from . import bidi_protocol as bp

    line = ("Focus update (data, do not read out): " + describe(event["state"]) +
            (". It was cast from " + str(NAMES.get(event["from"], event["from"])) if event.get("from") else "") + ".")
    with live.lock:
        calls = [c for c in live.calls.values() if not c.closed.is_set()]
    sent = 0
    for call in calls:
        if call.send(bp.session_append(line, "commentary")):
            sent += 1
    return sent
