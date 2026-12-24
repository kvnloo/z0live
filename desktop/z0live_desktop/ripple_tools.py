"""z0live -> Ripple: drive the Ripple desk by voice and project the live call onto it.

Ripple's side is `server/voice.ts` in kvnloo/ripple:
  POST /api/desk/voice-command  {verb, target?, level?, board?, url?, title?, utterance?}
       -> {ok, delivered, applied, say}   (say = one sentence for the voice)
  POST /api/desk/voice-state    {phase, heard?, said?, partial?, source?, delegation?, session?}
       -> pushed to every open desk over SSE at once (no polling)

Three entry points here:
  * `spoken_command(text)` turns an utterance ("put PR 26 on Ripple", "zoom out to HQ") into a
    command, in code, so delegation.handle runs it without an LLM round trip;
  * `execute(name, args)` runs the `control_ripple` / `show_on_ripple` tools (POST /v1/tools/<name>);
  * `RippleState` maps broker events (floor, transcripts, delegations) to call phases and posts
    them on a background thread, newest-wins, so a slow desk never slows the call.

Config (opt-in): RIPPLE_URL (the desk's origin; Z0LIVE_RIPPLE=on alone means http://127.0.0.1:43290),
RIPPLE_TOKEN or RIPPLE_TOKEN_FILE (the desk session's .token); Z0LIVE_RIPPLE=off wins.
The token is never logged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import ripple_room

LOG = logging.getLogger("z0live.ripple")

VERBS = ("focus_card", "open_diff", "open_pr", "switch_board", "zoom", "pin_artifact",
         "dismiss_card", "spotlight_next_attention", "show_controls")
LEVELS = ("overview", "focus", "detail")
PHASES = ("idle", "listening", "hearing", "thinking", "speaking", "offline")
DEFAULT_URL = "http://127.0.0.1:43290"

TOOLS = [
    {
        "type": "function",
        "name": "control_ripple",
        "description": (
            "Drive the Ripple desk (the big screen) when the user asks to show, focus, zoom, switch, pin or "
            "dismiss something on it. Returns one sentence to say."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "verb": {"type": "string", "enum": list(VERBS)},
                "target": {"type": "string", "description": "card, PR (\"PR 26\", \"elements#12\"), window or artifact, in the user's words"},
                "level": {"type": "string", "enum": list(LEVELS)},
                "board": {"type": "string"},
                "url": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["verb"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "show_on_ripple",
        "description": "Put one thing on the Ripple desk: a PR, a diff, a link or file, or a card by name. Returns one sentence to say.",
        "parameters": {
            "type": "object",
            "properties": {"what": {"type": "string"}, "title": {"type": "string"}},
            "required": ["what"],
            "additionalProperties": False,
        },
    },
]
TOOLS.append({
    "type": "function",
    "name": "drop_to_room",
    "description": (
        "Drop a ghost card on the SHARED meeting room board, where other participants can see it. Use only when "
        "the user asks to drop, share, post or send something to the room. Never include private memory or messages."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Short card title"},
            "body": {"type": "string", "description": "Card text"},
            "kind": {"type": "string", "enum": list(ripple_room.KINDS)},
            "url": {"type": "string", "description": "Optional https link"},
        },
        "required": ["title"],
        "additionalProperties": False,
    },
})
NAMES = tuple(t["name"] for t in TOOLS)


def enabled() -> bool:
    """Opt-in: Z0LIVE_RIPPLE=on or RIPPLE_URL set (so tests and other hosts never post to a live desk)."""
    flag = os.environ.get("Z0LIVE_RIPPLE", "").strip().lower()
    if flag in {"off", "0", "false", "no"}:
        return False
    return flag in {"on", "1", "true", "yes"} or bool(os.environ.get("RIPPLE_URL", "").strip())


def token() -> str:
    value = os.environ.get("RIPPLE_TOKEN", "").strip()
    if value:
        return value
    name = os.environ.get("RIPPLE_TOKEN_FILE", "").strip()
    if not name:
        return ""
    path = Path(name).expanduser()
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def base_url() -> str:
    return os.environ.get("RIPPLE_URL", DEFAULT_URL).strip().rstrip("/")


# -- spoken -> command ---------------------------------------------------------------

RIPPLE = re.compile(r"\b(?:on|to|onto|in)\s+(?:the\s+)?(?:ripple|desk|big screen|canvas)\b|\bripple\b", re.I)
FILLER = re.compile(r"^(?:(?:hey|ok(?:ay)?|so|please|can you|could you|would you|z0|zero)[, ]+)+|[.!?]+$|\bplease\b", re.I)
PR = re.compile(r"(?:\b([\w.-]+)\s+)?\b(?:pr|pull request|pull)\s*#?\s*(\d+)\b|\b([\w.-]+)#(\d+)\b", re.I)
NOT_REPO = {"the", "open", "show", "put", "on", "to", "focus", "diff", "zoom", "into", "at", "pin", "that", "this"}
# Without saying "Ripple" only these unmistakable desk phrasings count; everything else stays ask_z0 work.
BARE = re.compile(
    r"^(?:zoom (?:in|out|into|to)\b.*|dismiss(?: (?:it|that|this|the \w+(?: \w+)?))?|"
    r"focus (?:on )?(?:pr|the|card|window)\b.*|show (?:me )?the [\w.-]+ diff|open (?:the )?agent logs|"
    r"switch (?:to|over to) (?:the )?[\w .-]+ (?:board|track)|spotlight\b.*|what needs me next|show (?:the )?controls)$",
    re.I,
)


def _clean(text: str) -> str:
    t = " ".join(str(text).split())
    for _ in range(3):
        t = FILLER.sub("", t).strip(" ,")
    return t


def _pr(text: str) -> str | None:
    m = PR.search(text)
    if not m:
        return None
    if m.group(2):
        word = m.group(1)
        repo = word.lower() if word and word.lower() not in NOT_REPO else ""
        return f"{repo} PR {m.group(2)}".strip() if repo else f"PR {m.group(2)}"
    return f"{m.group(3).lower()}#{m.group(4)}"


def spoken_command(text: str) -> dict | None:
    """One utterance -> a Ripple command, or None when it is not a desk instruction."""
    if not isinstance(text, str) or not text.strip() or len(text) > 400:
        return None
    raw = _clean(text)
    mentioned = bool(RIPPLE.search(raw))
    t = _clean(RIPPLE.sub("", raw)) if mentioned else raw
    t = re.sub(r"\s+", " ", t).strip(" ,")
    if not mentioned and not BARE.match(t):
        return None
    low = t.lower()
    cmd: dict | None = None
    if re.match(r"^(?:dismiss|close|hide|get rid of)\b", low):
        rest = re.sub(r"^(?:dismiss|close|hide|get rid of)\s*", "", t, flags=re.I)
        rest = re.sub(r"^(?:it|that|this)$", "", rest, flags=re.I).strip()
        cmd = {"verb": "dismiss_card", **({"target": rest} if rest else {})}
    elif re.match(r"^zoom\b", low):
        rest = re.sub(r"^zoom\s*(?:in(?:to)?|out|into|to)?\s*(?:to|on)?\s*", "", t, flags=re.I).strip()
        rest = re.sub(r"^the\s+", "", rest, flags=re.I)
        if " out" in f" {low[4:]}" and (not rest or re.fullmatch(r"(?:hq|everything|all|the overview|overview|command hq)", rest, re.I)):
            cmd = {"verb": "zoom", "level": "overview"}
        elif re.match(r"^zoom (?:in|into)\b", low):
            cmd = {"verb": "zoom", "level": "detail", **({"target": rest} if rest else {})}
        else:
            cmd = {"verb": "zoom", "level": "focus", **({"target": rest} if rest else {})}
    elif re.search(r"\b(?:what needs me|needs my attention|next attention|spotlight|what'?s next)\b", low):
        cmd = {"verb": "spotlight_next_attention"}
    elif re.search(r"\bshow (?:the )?controls\b", low):
        cmd = {"verb": "show_controls"}
    elif m := re.match(r"^(?:switch|go|move|flip|change)(?: over)? to (?:the )?(.+?)(?: board)?$", t, re.I):
        cmd = {"verb": "switch_board", "board": m.group(1).strip()}
    elif re.search(r"\bdiff\b", low):
        pr = _pr(t)
        if pr:
            cmd = {"verb": "open_diff", "target": pr}
        else:
            m = re.search(r"(?:the\s+)?([\w.-]+)\s+diff\b", t, re.I)
            cmd = {"verb": "open_diff", "target": m.group(1) if m else t}
    elif re.match(r"^(?:focus|zoom)\b", low):
        rest = re.sub(r"^focus\s*(?:on\s*)?", "", t, flags=re.I).strip()
        cmd = {"verb": "focus_card", "target": rest} if rest else None
    elif (pr := _pr(t)) and re.match(r"^(?:put|show|open|bring up|pull up|display|throw)\b", low):
        cmd = {"verb": "open_pr", "target": pr}
    elif m := re.match(r"^(?:pin|put|show|open|bring up|pull up|display|throw)\s+(?:me\s+)?(?:up\s+)?(.+?)(?:\s+up)?$", t, re.I):
        what = m.group(1).strip()
        what = re.sub(r"^(?:the|a|an)\s+", "", what, flags=re.I)
        url = re.search(r"https://\S+", what)
        if url:
            cmd = {"verb": "pin_artifact", "url": url.group(0)}
        elif low.startswith("pin"):
            cmd = {"verb": "pin_artifact", "target": what}
        else:
            cmd = {"verb": "focus_card", "target": what}
    if cmd:
        cmd["utterance"] = " ".join(text.split())[:400]
    return cmd


def from_show(what: str, title: str | None = None) -> dict:
    """show_on_ripple's one argument -> a verb."""
    what = " ".join(str(what).split())
    if re.match(r"^https://", what):
        pr = re.search(r"github\.com/[\w.-]+/[\w.-]+/pull/\d+", what)
        verb = "open_diff" if pr and what.rstrip("/").endswith("/files") else "open_pr" if pr else "pin_artifact"
        return {"verb": verb, ("target" if pr else "url"): what, **({"title": title} if title else {})}
    cmd = spoken_command(f"show {what} on ripple") or {"verb": "focus_card", "target": what}
    cmd.pop("utterance", None)
    if title:
        cmd["title"] = title
    return cmd


# -- HTTP to Ripple --------------------------------------------------------------------

class RippleError(RuntimeError):
    pass


def _ctx():
    ca = os.environ.get("RIPPLE_CA")
    return ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()


def post(path: str, body: dict, timeout: float = 6.0, base: str | None = None, tok: str | None = None) -> dict:
    tok = token() if tok is None else tok
    req = urllib.request.Request(
        (base or base_url()) + path,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"content-type": "application/json", "x-ripple": "1", **({"authorization": "Bearer " + tok} if tok else {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as res:
            return json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read() or b"{}").get("error", "")
        except ValueError:
            pass
        raise RippleError(f"ripple {e.code}: {detail}".strip()) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RippleError(f"ripple unreachable: {getattr(e, 'reason', e)}") from None


def command(cmd: dict, **kw) -> dict:
    """Send one command; always returns {ok, say, ...} with a speakable sentence."""
    if not enabled():
        return {"ok": False, "say": "Ripple control is turned off."}
    body = {k: v for k, v in cmd.items() if k in {"verb", "target", "level", "board", "url", "title", "utterance"} and v}
    try:
        result = post("/api/desk/voice-command", body, **kw)
    except RippleError as e:
        LOG.warning("ripple command %s failed: %s", body.get("verb"), e)
        return {"ok": False, "say": "I couldn't reach Ripple.", "error": str(e)}
    say = str(result.get("say") or ("Done on Ripple." if result.get("ok") else "Ripple could not do that."))
    return {"ok": bool(result.get("ok")), "say": say, "applied": bool(result.get("applied")),
            "delivered": result.get("delivered", 0), "id": result.get("id")}


def execute(name: str, args: dict, **kw) -> dict:
    """POST /v1/tools/control_ripple | show_on_ripple | drop_to_room. Strict args, like the other broker tools."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be object")
    if name == "drop_to_room":
        if set(args) - {"title", "body", "kind", "url"} or not isinstance(args.get("title"), str) or not args["title"].strip():
            raise ValueError("drop_to_room requires title (and optional body, kind, url)")
        if any(not isinstance(v, str) for v in args.values()):
            raise ValueError("drop_to_room arguments are strings")
        return drop_card(**args)
    if name == "control_ripple":
        allowed = {"verb", "target", "level", "board", "url", "title"}
        if set(args) - allowed:
            raise ValueError("control_ripple takes only " + ", ".join(sorted(allowed)))
        if args.get("verb") not in VERBS:
            raise ValueError("control_ripple verb must be one of " + "|".join(VERBS))
        if "level" in args and args["level"] not in LEVELS:
            raise ValueError("level must be overview|focus|detail")
        if any(not isinstance(v, str) or len(v) > 2000 for v in args.values()):
            raise ValueError("control_ripple arguments are short strings")
        return command(dict(args), **kw)
    if name == "show_on_ripple":
        if set(args) - {"what", "title"} or not isinstance(args.get("what"), str) or not args["what"].strip():
            raise ValueError("show_on_ripple requires what (and optional title)")
        return command(from_show(args["what"], args.get("title")), **kw)
    raise LookupError("not a ripple tool")


# -- shared meeting room --------------------------------------------------------------
# A different board from the private desk above: it never uses RIPPLE_URL or its token.

def drop_card(title: str, body: str = "", kind: str = "note", url: str | None = None) -> dict:
    try:
        card = ripple_room.drop_ghost(title, body=body, kind=kind, url=url)
    except ripple_room.RoomError as e:
        return {"ok": False, "say": str(e)}
    return {"ok": True, "say": f"Dropped a ghost card to the {card['board']} room.",
            "id": card["id"], "board": card["board"]}


_PRONOUN = r"(?:that|this|it)(?:\s+(?:one|answer|reply|idea|summary))?"
# "the room", "our shared room", "the physics room" (a board name), never "the living room" style talk
_ROOM = r"(?:(?:the|our)\s+(?:shared\s+|meeting\s+|team\s+)?room|(?:the|our)\s+(?!(?:living|dining|bed|bath|chat|show|guest)\b)[\w-]+\s+room|shared\s+room)"
_SEND = r"(?:drop|share|post|send)"
DROP_COLON = re.compile(rf"^{_SEND}\s+(?:(?:this|a\s+note)\s+)?(?:to|in|into|on)\s+{_ROOM}\s*[:,\-–—]\s*(?P<note>.+)$", re.I)
DROP_TO = re.compile(rf"^{_SEND}\s+(?P<note>.+?)\s+(?:to|in|into|on|with)\s+{_ROOM}$", re.I)
LEAVE_ROOM = re.compile(r"^(?:leave|disconnect from|exit|drop out of)\s+(?:the\s+|our\s+)?shared\s+room$", re.I)
ROOM_STATUS = re.compile(
    r"^(?:(?:what(?:'s| is) the )?shared room status|(?:are|am) (?:we|i|you) (?:still )?in (?:the|a) shared room)$", re.I)
JOIN_ROOM = re.compile(r"^(?:join|connect to)\s+(?:the\s+|our\s+|a\s+)?shared\s+room(?:\s+(?:at\s+)?(?P<url>https?://\S+))?$", re.I)


def drop_to_room_command(text: str) -> dict | None:
    """One utterance -> a shared-room action, or None. Code only: no model decides what gets posted."""
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        return None
    t = _clean(text)
    if LEAVE_ROOM.match(t):
        return {"action": "leave"}
    if ROOM_STATUS.match(t):
        return {"action": "status"}
    if m := JOIN_ROOM.match(t):
        return {"action": "join", "url": m.group("url") or ""}
    m = DROP_COLON.match(t) or DROP_TO.match(t)
    if not m:
        return None
    note = m.group("note").strip(" ,:")
    if re.fullmatch(_PRONOUN, note, re.I):
        note = ""
    return {"action": "drop", "inline": note}


# -- live call state -> Ripple ------------------------------------------------------------

class RippleState:
    """Broker events -> one call state, posted newest-wins on a daemon thread (task changes are never skipped)."""

    def __init__(self, sender=None, min_gap: float = 0.0):
        self.sender = sender or (lambda body: post("/api/desk/voice-state", body, timeout=3.0))
        self.min_gap = min_gap
        self.lock = threading.Lock()
        self.wake = threading.Condition(self.lock)
        self.pending: list[dict] = []
        self.state: dict = {"phase": "idle"}
        self.thread: threading.Thread | None = None
        self.sent = 0
        self.failures = 0

    # mapping ---------------------------------------------------------------------------
    def observe(self, events) -> None:
        if not enabled() or not isinstance(events, list):
            return
        changed = False
        with self.lock:
            for item in events:
                if isinstance(item, dict):
                    changed = self._apply(item) or changed
        if changed:
            self._queue()

    def _apply(self, item: dict) -> bool:
        kind, data = item.get("type"), item.get("data") or {}
        text = " ".join(str(item.get("text") or "").split())[:500]
        s = self.state
        before = dict(s)
        if item.get("session_id"):
            s["session"] = str(item["session_id"])[:100]
        floor = data.get("state") if kind == "floor" else data.get("floor") if kind == "app_state" else None
        if floor == "user":
            s["phase"] = "hearing"
        elif floor == "assistant":
            s["phase"] = "speaking"
        elif floor == "quiet":
            s["phase"] = "thinking" if (s.get("delegation") or {}).get("status") == "running" else "listening"
        elif kind == "user_transcript" and text:
            s["heard"], s["partial"] = text, data.get("final", True) is False
            s["phase"] = "hearing" if s["partial"] else "thinking"
            if not s["partial"]:
                s.pop("said", None)
        elif kind == "assistant_transcript" and text:
            s["said"], s["phase"] = text, "speaking"
        elif kind == "tool_call":
            s["phase"] = "thinking"
        elif kind in {"barge_in", "cancel"}:
            s["phase"] = "hearing" if kind == "barge_in" else "listening"
        source = data.get("source")
        if source in {"voice", "typed", "t3"}:
            s["source"] = source
        return s != before

    def delegation(self, did: str, title: str, status: str) -> None:
        if not enabled():
            return
        with self.lock:
            self.state["delegation"] = {"id": str(did)[:100], "title": " ".join(str(title).split())[:120] or "work", "status": status}
            if status == "running":
                self.state["phase"] = "thinking"
            elif self.state.get("phase") == "thinking":
                self.state["phase"] = "listening"
        self._queue()

    def ended(self) -> None:
        with self.lock:
            self.state = {"phase": "idle"}
        self._queue()

    # delivery ----------------------------------------------------------------------------
    def body(self) -> dict:
        s = {k: v for k, v in self.state.items() if v not in (None, "")}
        s["at"] = int(time.time() * 1000)
        return s

    def _queue(self) -> None:
        with self.wake:
            body = self.body()
            if self.pending and self.pending[-1].get("delegation") == body.get("delegation"):
                self.pending[-1] = body
            else:
                self.pending.append(body)
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="ripple-state", daemon=True)
                self.thread.start()
            self.wake.notify()

    def _run(self) -> None:
        while True:
            with self.wake:
                if not self.pending:
                    self.wake.wait(30)
                    if not self.pending:
                        self.thread = None
                        return
                body = self.pending.pop(0)
            try:
                self.sender(body)
                self.sent += 1
            except Exception as e:  # never let the desk break the call
                self.failures += 1
                if self.failures in {1, 10, 100}:
                    LOG.warning("ripple state post failed (%d): %s", self.failures, e)
            if self.min_gap:
                time.sleep(self.min_gap)

    def flush(self, timeout: float = 2.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if not self.pending:
                    return True
            time.sleep(0.01)
        return False


_STATE: RippleState | None = None
_STATE_LOCK = threading.Lock()


def state() -> RippleState:
    global _STATE
    with _STATE_LOCK:
        if _STATE is None:
            _STATE = RippleState()
        return _STATE


def tap(add_events):
    """Wrap Store.add_events so every accepted batch (phone, t3code, bidi live) also reaches Ripple."""
    def wrapped(device, events):
        result = add_events(device, events)
        try:
            state().observe(events)
        except Exception:  # the broker's answer never depends on the desk
            LOG.exception("ripple state observe failed")
        return result
    setattr(wrapped, "__wrapped__", add_events)
    return wrapped
