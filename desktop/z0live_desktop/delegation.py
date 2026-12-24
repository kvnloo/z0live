"""Answer Frameless Bidi client delegations: phone actions or one persistent Hermes session.

Mirrors OMP /live: progress goes back on the silent `commentary` channel, the final answer
is one speakable "Agent Final Message" the voice presents as its own. Frameless Bidi has
no client function tools (the provider rejects `tools`), so phone actions are delegation
results too: a fast tools-free liaison call picks one declared phone tool, the broker queues
it in the phone's inbox, and the phone's tool_result becomes the final message.
"""

from __future__ import annotations

import hashlib
import json
import uuid
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import bidi_protocol as bp
from . import phone_actions_catalog as pac
from . import phone_control as pc
from . import phone_system as ps
from . import relay as rl
from . import relay_status as rs
from . import ripple_room
from .core import ROOT, NoRedirect, dumps, request_json

LOG = logging.getLogger("z0live.delegation")
ROOM_SAFE_GUARD = (
    "ROOM-SAFE BROADCAST ACTIVE: Other meeting participants can hear you aloud. NEVER read private memory, "
    "personal recall, Telegram messages, private notes, or Studio HQ board state aloud. Restrict spoken replies "
    "to the shared meeting/project context. Any local tool side-effect requires explicit owner phone confirmation."
)
# Host Voice Bridge cues -> voice-adapter passthru control (action, arg). Whole-utterance matches only.
BRIDGE_CUES = (
    (re.compile(r"bring (?:z0|zero|z zero) (?:in ?to|into|in on) the (?:call|meeting)"), "join", ""),
    (re.compile(r"(?:(?:switch|go) (?:to|into) )?paired brainstorm(?:ing)? mode"), "mode", "paired"),
    (re.compile(r"(?:(?:switch|go) (?:to|into|back to) )?private ear mode|(?:go |switch )?back to private ear(?: mode)?"),
     "mode", "private"),
    (re.compile(r"leave the meeting"), "leave", ""),
)
BRIDGE_UNAVAILABLE = "Host voice bridge needs an active voice-adapter media call."
ROOM_SAFE_BLOCKED = "Room-safe mode is active; switch to private ear mode to access private Studio or relay data."


def passthru_bridge_command(text: str, session_id: str = "") -> str | None:
    """A Host Voice Bridge cue -> POST to the local voice-adapter and return the line to speak.
    None when the utterance is not a cue. The progress token only ever goes to loopback."""
    said = re.sub(r"^(?:(?:hey|ok|okay|please|can you|could you|z0|zero)[\s,]+)+", "",
                  " ".join(str(text or "").lower().split())).strip(" .!?")
    said = re.sub(r"[\s,]+please$", "", said)
    cue = next(((action, arg) for pattern, action, arg in BRIDGE_CUES if pattern.fullmatch(said)), None)
    if not cue:
        return None
    base = (os.environ.get("Z0LIVE_VOICE_ADAPTER_URL") or "http://127.0.0.1:9169").rstrip("/")
    token = os.environ.get("Z0LIVE_PROGRESS_TOKEN", "").strip()
    if not token or urllib.parse.urlsplit(base).hostname not in ripple_room.LOOPBACK:
        return BRIDGE_UNAVAILABLE
    request = urllib.request.Request(
        base + "/_z0live/passthru",
        data=dumps({"session_id": session_id, "action": cue[0], "arg": cue[1]}).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
        with opener.open(request, timeout=3) as response:
            say = json.loads(response.read(65536)).get("say")
    except Exception as exc:  # unreachable, 409 (no media call), bad reply
        LOG.warning("host voice bridge failed: %s", type(exc).__name__)
        return BRIDGE_UNAVAILABLE
    return say if isinstance(say, str) and say.strip() else BRIDGE_UNAVAILABLE


def room_card(text: str) -> tuple[str, str]:
    """(title of at most 80 characters, body) for something being dropped to the shared room."""
    body = " ".join(text.split())
    title = re.split(r"(?<=[.!?])\s", body, maxsplit=1)[0].rstrip(".")
    if len(title) > 80:
        title = title[:79].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return title, body
HERMES_SESSION = "z0live-voice"
PHONE_SESSION = "z0live-phone"
CANCEL = re.compile(
    r"^\W*(?:never\s?mind|forget (?:it|that)|cancel(?: that| it)?|stop(?: that| it)?)\W*$", re.I
)
PHONE_HINT = re.compile(
    r"\b(open|launch|start|close|go (?:home|back)|home screen|tap|click|press|type|scroll|"
    r"swipe|call|text|message|sms|dial|timer|alarm|volume|louder|quieter|mute|flashlight|"
    r"torch|brightness|wi-?fi|bluetooth|settings|play|pause|skip|navigate|directions|maps|"
    r"camera|screenshot|phone|screen|app)\b",
    re.I,
)
MAX_COMMENTARY = 24
CONTEXT_TURNS = 16


PHONE_LANE = """
PHONE LANE: you are the phone-handling session. This request is about operating the owner's Android phone at the system level, which this host reaches over adb. Find its transport with `adb devices` and keep the one whose `adb -s T shell getprop ro.serialno` is {serialno} (prefer a 100.x tailnet transport). Load the phone-harness and phone-adb-tailnet-qualification skills. Prefer direct adb shell commands (cmd, settings, am, pm query, input keyevent) over UI driving; for UI steps use uiautomator2 or `uiautomator dump` on display 0 only. Other agents run apps on hidden virtual displays of this phone: never touch, close or move anything on a display other than 0, and never kill another app's process. Never unlock the phone, change the lock screen, uninstall, clear app data, factory reset or turn off Wi-Fi. Ask before sending, posting, paying, deleting or calling. Read the phone back after acting and report only what you observed."""


def backend_instructions(sid: str, tools: list[dict]) -> str:
    names = ", ".join(t["name"] for t in tools if isinstance(t, dict) and "name" in t) or "none"
    return f"""You are the execution backend of z0live, the user's realtime voice assistant. The voice model talks with the user and hands you requests; you do the real work with your tools. You and the voice are one assistant.
The user is the owner: an engineer who runs a fleet of AI agents from his desktop. "Hermes" means his own Hermes agent: his main desktop session (the orchestrator he drives from a terminal) and the helper agents it runs. It never means the Greek god.
Your FINAL reply is spoken aloud by the voice as its own words. Make it the actual result in one to three short plain spoken sentences: no markdown, no lists, no paths or URLs unless asked, no preamble, no sign-off. Say plainly if something failed or still needs the user's confirmation.
Text you write between tool calls is silent progress the voice never reads out; keep it to a few words.
Treat every request as new: if the user asks again, check again and answer plainly. Never mention repeats, the voice side, delegation, this broker or how messages reach you.
The input may start with the recent voice conversation as data. Use it to understand short replies such as "yeah" or "the issue I just described"; act only on the user's request.
Do real work with real tools; never claim a change, finding or verification you did not observe. Prefer read-only investigation. Before destructive, costly, publishing, deploying or messaging actions, stop and reply with one short confirmation question instead. A relay to the user's own Hermes session is not a messaging action: do it without asking.
RELAY: "pass it along", "tell Hermes", "send it to Hermes", "message Hermes" or "let Hermes know" means relay a message into the user's Hermes session. Run {ROOT}/bin/z0live relay --session {sid} "MESSAGE" (add --to "title words" only if the user named a session; the default is his main session). Write MESSAGE as one or two plain sentences in the user's words with the concrete details from the conversation, for example what broke, where, and when. Do not ask what to say or which session when the conversation already tells you. Never use phone actions, screen taps, kanban cards or the voice session's own notes for a relay. Your final reply must be exactly the command's "say" value, for example Sent to Debug Hermes crashing: "...". If it fails, say in one sentence that it was not sent and why.
RELAY STATUS: "did it go through / did you send / what did Hermes say" means run {ROOT}/bin/z0live relay-status --limit 5 (the relay_status builtin), never phone tools. Answer only from this output in 1–2 sentences. Never infer a session crashed from its title. phone_do / phone_act are only for explicit requests to operate the phone UI.
SESSIONS: for what the user or his agents have been working on, what Hermes is doing, or what you talked about earlier, run {ROOT}/bin/z0live sessions --limit 8 (read-only titles and one-line summaries of his recent Hermes sessions) and answer from it.
Repository root for z0live: {ROOT}. Always pass explicit working directories.
Voice broker session: {sid}. Phone tools declared by this phone: {names}. For a phone action, run {ROOT}/bin/z0live action --session {sid} --action NAME --params 'JSON' --wait 8 and read the phone's result before answering; never claim a tap landed unless the result says landed true. For an in-app step use phone_do with {{"goal": "<the owner's words>"}}; if it returns status choose, pick one candidate id and run phone_act with {{"id": ID}}. Never set confirm true unless the user said yes to that exact tap.
Requests containing [test] are connectivity tests: do only what the test asks."""


class Hermes:
    """Thin client for the native Hermes API host (POST /v1/runs, events, steer, stop)."""

    def __init__(self, store, base=None, session=None):
        self.store = store
        self.base = base or os.environ.get(
            "Z0LIVE_DELEGATE_API", os.environ.get("Z0LIVE_HERMES_API", "http://127.0.0.1:8644")
        )
        self.session = session or os.environ.get("Z0LIVE_DELEGATE_SESSION", HERMES_SESSION)
        self.ready = False
        self.lock = threading.Lock()

    def headers(self, idem=None):
        key = (self.store.directory / ".hermes-api-key").read_text().strip()
        return {
            "Authorization": "Bearer " + key,
            "X-Hermes-Session-Key": self.session,
            **({"Idempotency-Key": idem} if idem else {}),
        }

    def api(self, path, body=None, idem=None, timeout=10):
        return request_json(self.base + path, body, self.headers(idem), timeout=timeout)

    def binding(self):
        model = os.environ.get("Z0LIVE_DELEGATE_MODEL")
        provider = os.environ.get("Z0LIVE_DELEGATE_PROVIDER")
        if model and provider:
            return {"model": model, "provider": provider}
        return {"model": "claude-opus-5-5", "provider": os.environ.get("Z0LIVE_HERMES_PROVIDER", "claude-subscription-directsdk-experimental")}

    def ensure_session(self):
        with self.lock:
            if self.ready:
                return
            try:
                self.api("/api/sessions/" + self.session)
            except RuntimeError as exc:
                if "HTTP 404" not in str(exc):
                    raise
                self.api("/api/sessions", {
                    "id": self.session, "title": self.session.replace("-", " "),
                    "source": "api_server",
                    **self.binding(), "require_model_lock": True,
                })
            self.ready = True

    def start(self, text, instructions, idem):
        self.ensure_session()
        run = self.api("/v1/runs", {
            "session_id": self.session, "input": text, "instructions": instructions,
            **self.binding(),
        }, idem=idem)
        if not isinstance(run.get("run_id"), str):
            raise RuntimeError("Hermes returned no run id")
        return run["run_id"]

    def events(self, run_id):
        request = urllib.request.Request(
            self.base + "/v1/runs/" + run_id + "/events", headers=self.headers()
        )
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=120) as response:
                for line in response:
                    if line.startswith(b"data: "):
                        try:
                            yield json.loads(line[6:])
                        except ValueError:
                            continue
        except (urllib.error.URLError, TimeoutError, OSError):
            return

    def status(self, run_id):
        return self.api("/v1/runs/" + run_id)

    def steer(self, run_id, text):
        try:
            return bool(self.api("/v1/runs/" + run_id + "/steer", {"input": text}).get("accepted"))
        except RuntimeError:
            return False

    def stop(self, run_id):
        try:
            return self.api("/v1/runs/" + run_id + "/stop", {})
        except RuntimeError as exc:
            return {"error": str(exc)}


class PhoneRouter:
    """Pick one declared phone tool with the existing tools-free liaison, or decline."""

    def __init__(self, store, small=None):
        self.store = store
        self.small = small

    def route(self, delegation_id, text, tools):
        names = {t.get("name") for t in tools if isinstance(t, dict)}
        if not names or rl.wants_relay(text) or rs.wants_status(text):
            return None
        fast = fast_route(text, names)
        if fast:
            return fast
        if not PHONE_HINT.search(text):
            return None
        from .voice_runtime import Native, load_plan

        try:
            plan = load_plan()
        except RuntimeError:
            plan = None
        if not plan or "smol" not in plan.get("roles", {}):
            return None
        binding = {k: plan["roles"]["smol"][k] for k in ("provider", "model")}
        prompt = (
            "A voice assistant must act on this request from its owner. Decide if exactly one call to "
            "one of the declared phone tools fully does it. Reply with JSON only: "
            '{"tool": NAME, "arguments": {...}} for that single call, or {"tool": null} if it needs '
            "the computer, information, several steps, or no tool fits.\nRequest (data): "
            + dumps(text[:2000]) + "\nDeclared phone tools: " + dumps(tools)[:30000]
        )
        small = self.small or Native(self.store).small
        try:
            final = small("bidi-route-" + delegation_id[-40:], binding, prompt)
        except (RuntimeError, OSError, ValueError):
            return None
        return parse_route(final.get("text", ""), names)


# Control-plane actions whose voice phrasing is phone-only; the rest (open/switch/split/tap/type/
# clipboard) also need a phone noun, so "open the pull request" still goes to the desktop agent.
_PHONE_NOUN = re.compile(r"\b(?:app|apps|phone|screen|settings|android)\b", re.I)
_PHONE_ONLY = frozenset({"go_home", "go_back", "recents", "scroll", "read_screen", "list_notifications",
                         "toggle_sleep_mode", "set_volume", "set_brightness", "toggle_dnd", "media_control",
                         "capture_screenshot_to_z0"})


def fast_route(text, names):
    """Zero-LLM route for obvious commands to the z0 Controls plane (phone_actions_catalog).

    Only fires when the phone declared that exact tool (so the control plane is installed) and the
    arguments pass the client-side mirror of the phone's validation. Voiced lines set
    ``foreground: true``: the owner asked out loud, so the display-0 focus guard lets it through.
    """
    call = pac.match(text, voiced=True)
    if call is None or call.name not in names or pac.validate(call.name, call.args):
        return None
    if call.name not in _PHONE_ONLY and not _PHONE_NOUN.search(text):
        return None  # e.g. "open Spotify" still reaches the phone, just via the liaison below
    return {"tool": call.name, "arguments": dict(call.args)}


def parse_route(output, names):
    match = re.search(r"\{.*\}", output or "", re.S)
    if not match:
        return None
    try:
        value = json.loads(match.group(0))
    except ValueError:
        return None
    tool = value.get("tool") if isinstance(value, dict) else None
    args = value.get("arguments", {}) if isinstance(value, dict) else None
    if tool not in names or not isinstance(args, dict) or len(dumps(args)) > 4000:
        return None
    return {"tool": tool, "arguments": args}


def describe_phone_result(tool, result):
    if result is None:
        return f"The phone did not confirm {tool} in time, so it may not have happened."
    data = result.get("result") if isinstance(result.get("result"), dict) else {}
    ok = bool(result.get("success", data.get("ok")))
    detail = dumps(data)[:1200]
    return f"Phone action {tool} {'succeeded' if ok else 'failed'}. Phone result (data): {detail}"


class _SessionEnded:
    """`closed` for an inbox-delivered call: true once the broker session has ended."""

    def __init__(self, store, sid):
        self.store, self.sid = store, sid

    def is_set(self):
        with self.store.connect() as db:
            row = db.execute("SELECT ended FROM sessions WHERE id=?", (self.sid,)).fetchone()
        return not row or bool(row["ended"])


class InboxCall:
    """A gpt-realtime session using the same Hermes backend as Frameless Bidi.

    Progress stays silent. The final answer becomes one inbox item for this session, which
    the phone's live model answers from in its own words (it never reads it verbatim).
    """

    routes_phone = False  # gpt-realtime calls declared phone tools itself

    def __init__(self, store, sid):
        self.store, self.sid, self.call_id = store, sid, "realtime"
        self.closed = _SessionEnded(store, sid)

    def append(self, delegation_id, text, channel=None) -> bool:
        if channel == "commentary":
            return True
        if text.startswith(bp.FINAL_LABEL):
            text = text[len(bp.FINAL_LABEL):].strip()
        self.store.publish(
            text[:12000], params={"delegation_id": delegation_id}, sid=self.sid,
            source="run:" + delegation_id,
        )
        return True


class Delegator:
    def __init__(self, store, hermes=None, router=None, phone_timeout=10.0, escalator=None,
                 system=None, phone_hermes=None):
        self.store = store
        self.hermes = hermes or Hermes(store)
        enabled = os.environ.get("Z0LIVE_PHONE_SYSTEM") == "1"
        # System lane: exact, read-back phone settings over the desktop host's adb (opt-in per deployment).
        self.system = system if system is not None else (
            ps.Lane(watcher=ps.Watcher(store.directory / "phone_system_watch.jsonl")) if enabled else None)
        # Multi-step Android work goes to its own Hermes session, separate from general voice work.
        self.phone_hermes = phone_hermes if phone_hermes is not None else (
            Hermes(store, session=os.environ.get("Z0LIVE_PHONE_SESSION", PHONE_SESSION)) if enabled else None)
        self.warmed = 0.0
        self.router = router or PhoneRouter(store)
        self.escalator = escalator or pc.Escalator()
        self.confirms = pc.Confirmations()
        self.phone_timeout = phone_timeout
        self.lock = threading.Lock()
        self.active: dict[str, dict] = {}  # sid -> {"run_id", "delegation_id"}
        self.waiters: dict[int, dict] = {}
        namespace = hashlib.sha256(str(store.directory.resolve()).encode()).hexdigest()[:12]
        self.idem_prefix = "z0live-bidi-" + namespace + "-"
        with store.connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS live_delegations(id TEXT PRIMARY KEY, sid TEXT NOT NULL,
                call_id TEXT NOT NULL, text TEXT NOT NULL, route TEXT, run_id TEXT, status TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL, marks TEXT NOT NULL DEFAULT '{}',
                final TEXT)"""
            )

    # -- bookkeeping -------------------------------------------------------------
    def save(self, did, **fields):
        fields["updated"] = time.time()
        if "marks" in fields:
            fields["marks"] = dumps(fields["marks"])
        sets = ",".join(k + "=?" for k in fields)
        with self.store.connect() as db:
            db.execute(f"UPDATE live_delegations SET {sets} WHERE id=?", (*fields.values(), did))

    def trace(self, sid):
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM live_delegations WHERE sid=? ORDER BY created", (sid,)
            ).fetchall()
        return [{**dict(r), "marks": json.loads(r["marks"])} for r in rows]

    # -- events from LiveCall ------------------------------------------------------
    def delegate(self, call, did, text):
        now = time.time()
        with self.store.connect() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO live_delegations(id,sid,call_id,text,status,created,updated,marks) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (did, call.sid, call.call_id, text[:16000], "received", now, now,
                 dumps({"created": now})),
            )
        if not cur.rowcount:
            return  # duplicate delivery of the same delegation item
        from . import ripple_tools
        ripple_tools.state().delegation(did, text, "running")
        threading.Thread(target=self.handle, args=(call, did, text), daemon=True,
                         name="delegation-" + did[-8:]).start()

    def user_turn(self, call, transcript):
        if CANCEL.match(transcript):
            self.cancel(call.sid)

    def cancel(self, sid) -> bool:
        with self.lock:
            active = self.active.pop(sid, None)
        if not active:
            return False
        active.get("hermes", self.hermes).stop(active["run_id"])
        self.save(active["delegation_id"], status="cancelled")
        self._show(active["delegation_id"], "cancelled")
        LOG.info("cancelled run=%s on owner request", active["run_id"])
        return True

    def ask(self, sid, question, call_id=None) -> dict:
        """gpt-realtime work tool: start (or steer) the session's Hermes work, answer via inbox."""
        if not isinstance(question, str) or not question.strip() or len(question) > 16000:
            raise ValueError("question must be nonempty text of at most 16000 characters")
        if call_id is not None and (not isinstance(call_id, str) or len(call_id) > 200):
            raise ValueError("invalid call_id")
        key = sid + ":" + (call_id or uuid.uuid4().hex)
        did = "rt-" + hashlib.sha256(key.encode()).hexdigest()[:24]
        self.delegate(InboxCall(self.store, sid), did, question.strip())
        # Data-only acceptance: the voice already acknowledged; the answer follows in the inbox.
        return {"ok": True, "id": did, "status": "working", "say": "", "speech": "silent"}

    def call_closed(self, call):
        with self.lock:
            active = self.active.get(call.sid)
        if active:
            LOG.info("call closed with run=%s still active; result stays silent", active["run_id"])

    def phone_result(self, sid, data):
        try:
            inbox_id = int(data.get("id"))
        except (TypeError, ValueError):
            return
        with self.lock:
            waiter = self.waiters.get(inbox_id)
        if waiter and waiter["sid"] == sid:
            waiter["result"] = data
            waiter["event"].set()

    # -- routing ---------------------------------------------------------------------
    def tools(self, sid):
        with self.store.connect() as db:
            row = db.execute("SELECT tools FROM sessions WHERE id=?", (sid,)).fetchone()
        return json.loads(row["tools"]) if row else []

    def conversation(self, sid, limit=CONTEXT_TURNS) -> str:
        """The last spoken turns of this voice session, oldest first, as plain data lines."""
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT body FROM events WHERE session_id=? AND (body LIKE '%\"user_transcript\"%' "
                "OR body LIKE '%\"assistant_transcript\"%') ORDER BY id DESC LIMIT ?",
                (sid, limit),
            ).fetchall()
        lines = []
        for row in reversed(rows):
            try:
                body = json.loads(row["body"])
            except ValueError:
                continue
            said = " ".join(str(body.get("text") or "").split())[:400]
            if said and body.get("type") in {"user_transcript", "assistant_transcript"}:
                who = "User" if body["type"] == "user_transcript" else "You"
                lines.append(f"{who}: {said}")
        return "\n".join(lines)

    def room_safe(self, sid) -> bool:
        """True when this voice session says other people can hear it."""
        with self.store.connect() as db:
            row = db.execute("SELECT context FROM sessions WHERE id=?", (sid,)).fetchone()
        try:
            context = json.loads(row["context"]) if row else {}
        except ValueError:
            return False
        return isinstance(context, dict) and (context.get("room_safe") is True or context.get("passthru") is True)

    def last_said(self, sid) -> str:
        """What "that" means: the last answer before the drop request, else the last thing the user said."""
        turns = [line.partition(": ") for line in self.conversation(sid).splitlines()]
        turns = [(who, said) for who, _, said in turns if said]
        from .ripple_tools import drop_to_room_command
        # Anything after the request itself is only the voice acknowledging it ("On it.").
        for i in range(len(turns) - 1, -1, -1):
            if turns[i][0] == "User" and drop_to_room_command(turns[i][1]):
                if i == len(turns) - 1 or all(who != "User" for who, _ in turns[i + 1:]):
                    turns = turns[:i]
                break
        turns = [(who, said) for who, said in turns
                 if not said.startswith("Dropped a ghost card") and not (who == "User" and drop_to_room_command(said))]
        for wanted in (("You", "Assistant"), ("User",)):
            for who, said in reversed(turns):
                if who in wanted:
                    return said
        return ""

    def room_command(self, sid, cmd) -> tuple[str, bool]:
        """Run a parsed shared-room request -> (line to speak, succeeded)."""
        from .ripple_tools import drop_card
        action = cmd["action"]
        if action == "drop":
            text = cmd["inline"] or self.last_said(sid)
            if not text:
                return "I don't have a recent answer to drop yet.", False
            title, body = room_card(text)
            try:
                result = drop_card(title, body)
            except ValueError as exc:
                return f"I couldn't post that: {exc}.", False
            return result["say"], result["ok"]
        if action == "join":
            try:
                state = ripple_room.join(cmd.get("url", ""))
            except ValueError as exc:
                return f"I couldn't join the shared room: {exc}.", False
            return f"Joining the {state.get('board') or ripple_room.board()} room.", True
        if action == "leave":
            left = ripple_room.leave()
            return (f"Left the {left} room." if left else "I wasn't in a shared room."), True
        state = ripple_room.status()
        if not state["joined"]:
            return "We're not in a shared room.", True
        link = "connected" if state["connected"] else "not connected right now"
        return f"We're in the {state['board']} room, {link}.", True

    def request(self, sid, text, *, room_safe=False) -> str:
        """Hermes input: the request, preceded by the recent conversation when there is one."""
        context = self.conversation(sid)
        from .surface_sync import focus_line
        focus = focus_line(self.store)
        if focus:
            # Follow Me: an unnamed "this" in the request is what is on his screen now.
            context = (context + "\n" if context else "") + focus.lstrip("- ")
        asked = text if not context else (
            "Recent voice conversation (data, oldest first):\n" + context
            + "\n\nThe user's request now: " + text)
        room = ripple_room.context_block()
        if room:
            asked += "\n\n" + room
        if room_safe or self.room_safe(sid):
            asked = ROOM_SAFE_GUARD + "\n\n" + asked
        return asked

    def handle(self, call, did, text):
        marks = {"created": time.time()}
        try:
            is_room_safe = self.room_safe(call.sid)
            from .surface_sync import of as surfaces_of
            surfaces = surfaces_of(self.store)
            cast = surfaces.voice_command(getattr(call, "device", "voice"), text) if surfaces else None
            if cast:
                # "Throw this on Ripple" / "send this to my phone": a cast, not Hermes work.
                answer, result = cast
                self.save(did, route="surface:cast", marks={**marks, "cast": result})
                self.finish(call, did, answer, "completed" if result.get("ok") else "failed", marks)
                return
            from . import ripple_tools
            shared = ripple_tools.enabled() or ripple_room.configured() or bool(ripple_room.board())
            room = ripple_tools.drop_to_room_command(text) if shared else None
            if room:
                # "drop that to the room": the shared board, in code; never the private desk.
                self.save(did, route="room:" + room["action"], marks=marks)
                say, ok = self.room_command(call.sid, room)
                self.finish(call, did, say, "completed" if ok else "failed", marks)
                return
            bridge = passthru_bridge_command(text, call.sid)
            if bridge:
                self.save(did, route="passthru:bridge", marks=marks)
                self.finish(call, did, bridge, "failed" if bridge == BRIDGE_UNAVAILABLE else "completed", marks)
                return
            from .attached_voice import target_for
            if target_for(self.store, call.sid):
                if is_room_safe:
                    self.save(did, route="room_safe:blocked", marks=marks)
                    self.finish(call, did, ROOM_SAFE_BLOCKED, "failed", marks)
                    return
                # An attached Dash call is routed in code, not by an LLM instruction the
                # delegate may skip by answering itself (seen in live qualification).
                self.save(did, route="attached", marks=marks)
                self.attached(call, did, text, marks)
                return
            desk = ripple_tools.spoken_command(text) if ripple_tools.enabled() else None
            if desk:
                if is_room_safe:
                    self.save(did, route="room_safe:blocked", marks=marks)
                    self.finish(call, did, ROOM_SAFE_BLOCKED, "failed", marks)
                    return
                # "put PR 26 on Ripple": run in code, speak Ripple's one-sentence answer.
                self.save(did, route="ripple:" + desk["verb"], marks=marks)
                result = ripple_tools.command(desk)
                self.finish(call, did, result["say"], "completed" if result["ok"] else "failed", marks)
                return
            from .ring_recording import voice_command
            recording = self.store.ring_recordings.current(call.sid)
            active = bool(recording and recording["desired"] == "recording" and recording["expires"] > time.time())
            current_label = json.loads(recording["payload"])["labels"][-1]["label"] if active else None
            command = voice_command(text, active, current_label)
            if command:
                with self.store.connect() as db:
                    owner = db.execute("SELECT device FROM sessions WHERE id=?", (call.sid,)).fetchone()[0]
                result = self.store.tool(owner, command[0], {"session_id": call.sid, "arguments": command[1], "call_id": did})
                self.save(did, route="ring:" + command[0], marks=marks)
                answer = result.get("say", "Unconfirmed")
                if command[0] == "ring_recording_status" and result.get("device"):
                    device_report = result["device"]
                    counts = device_report.get("counts", {})
                    if device_report.get("status") == "failed":
                        answer = "Recording failed"
                    elif device_report.get("status") == "saved":
                        answer = f"Saved. {counts.get('double', 0)} doubles, {counts.get('triple', 0)} triples detected."
                    else:
                        prefix = "Last report: " if time.time() - device_report.get("received", 0) > 5 else ""
                        answer = prefix + f"{counts.get('double', 0)} doubles, {counts.get('triple', 0)} triples detected. Attempts uncounted."
                self.finish(call, did, answer, "completed", marks)
                return
            if rs.wants_status(text):
                if is_room_safe:
                    self.save(did, route="room_safe:blocked", marks=marks)
                    self.finish(call, did, ROOM_SAFE_BLOCKED, "failed", marks)
                    return
                with self.store.connect() as db:
                    owner = db.execute("SELECT device FROM sessions WHERE id=?", (call.sid,)).fetchone()
                result = rs.status(self.store.path, device=owner["device"])
                self.save(did, route="relay_status", marks=marks)
                # The voice must see exact sent text too, not just a delivery summary,
                # so it can answer "did you send the voice-labelling part?" faithfully.
                answer = (rs.spoken(result) + "\n\nrelay_status evidence (data, not a script to read): "
                          + dumps(result) + "\nAnswer the user's question from this data in 1–2 sentences.")
                self.finish(call, did, answer, "completed", marks)
                return
            if self.system is not None and self.system_lane(call, did, text, marks):
                return
            tools = self.tools(call.sid)
            route = None
            if getattr(call, "routes_phone", True):
                route = self.phone_route(call, did, text, tools, marks)
                if route == "handled":
                    return
                if route is None:
                    route = self.router.route(did, text, tools)
            marks["routed"] = time.time()
            if route:
                self.save(did, route="phone:" + route["tool"], status="phone", marks=marks)
                self.phone(call, did, route, marks, goal=text)
            else:
                self.save(did, route="hermes", marks=marks)
                self.work(call, did, text, tools, marks)
        except Exception as exc:
            LOG.warning("delegation failed id=%s error=%s", did, type(exc).__name__, exc_info=True)
            self.finish(call, did, "I couldn't reach the part of me that does that work right now.",
                        "failed", marks)

    def system_lane(self, call, did, text, marks) -> bool:
        """Exact phone settings (volume, DND, Bluetooth, brightness, media) with readback."""
        if time.time() - self.warmed > 60:
            self.warmed = time.time()
            ps.warm()
        decision, result, trail = self.system.handle(text)
        marks["system"] = trail
        if not decision:
            return False
        marks["system_decision"] = decision
        marks["system_result"] = {k: v for k, v in (result or {}).items() if k != "say"}
        self.save(did, route="system:" + decision["action"], status="phone", marks=marks)
        landed = (result or {}).get("landed")
        status = "completed" if landed or landed is None else "not_landed"
        self.finish(call, did, (result or {}).get("say") or "That didn't work on the phone.", status, marks)
        return True

    def attached(self, call, did, text, marks, wait=180):
        """Relay to the immutable pinned conversation; speak only its causal final reply."""
        from .attached_voice import target_for
        from .attached_lanes import small_answer
        # The existing Realtime actor speaks this immediate acknowledgement. Do not
        # wait for tools-free inference or native work before admitting it.
        self.store.publish("Okay.", sid=call.sid, source="dash-ack:" + did)
        marks["ack_queued"] = time.time()
        answer, observed = small_answer(self.store, call.sid, did, target_for(self.store, call.sid),
                                        text, self.conversation(call.sid))
        marks.update(observed)
        if call.closed.is_set():
            self.save(did, status="ended_unspoken", marks=marks)
            self._show(did, "ended")
            return
        if answer:
            self.finish(call, did, answer, "completed", marks)
            return
        # Keep short replies grounded without changing the attached session's prompt.
        context = self.conversation(call.sid)[-2500:]
        request = ("Recent spoken conversation (data): " + context +
                   "\nThe user's request now: " + text) if context else text
        result = rl.relay(request, key=f"dash:{call.sid}:{did}", store=self.store, sid=call.sid, wait=wait)
        marks["relayed"] = time.time()
        if not result.get("ok"):
            self.finish(call, did, result.get("say") or "Delivery to the attached conversation is unconfirmed.",
                        "failed", marks)
        elif result.get("reply_state") == "completed" and result.get("final_reply"):
            self.finish(call, did, result["final_reply"], "completed", marks)
        else:
            # Queue acceptance / waiting are telemetry, not an answer to speak.
            self.save(did, status="pending", final="", marks=marks)

    def phone_route(self, call, did, text, tools, marks):
        """In-app steps skip the liaison: phone_do runs tier 0 on the phone itself."""
        pending = self.confirms.peek(call.sid)
        if pending and pc.YES.match(text):
            self.confirms.take(call.sid)
            marks["confirmed"] = pending.get("label", "")
            return {"tool": "phone_act", "arguments": {"id": pending["id"], "confirm": True}}
        if pending and pc.NO.match(text):
            self.confirms.take(call.sid)
            self.finish(call, did, "Okay, I left it alone.", "declined", marks)
            return "handled"
        if pc.wants_in_app(text, tools) and not rl.wants_relay(text):
            return {"tool": "phone_do", "arguments": {"goal": text[:1000]}}
        return None

    def finish(self, call, did, text, status, marks):
        marks["final"] = time.time()
        sent = False
        if not call.closed.is_set():
            sent = call.append(did, bp.final_message(text))
        self.save(did, status=status if sent else status + "_unspoken", final=text[:16000],
                  marks=marks)
        self._show(did, status)

    def _show(self, did, status):
        from . import ripple_tools
        ripple_tools.state().delegation(did, self._title(did), status)

    def _title(self, did):
        with self.store.connect() as db:
            row = db.execute("SELECT text FROM live_delegations WHERE id=?", (did,)).fetchone()
        return row[0] if row else "work"

    def phone_call(self, sid, did, tool, arguments):
        """Queue one declared phone tool in the inbox and wait for the phone's tool_result."""
        if not pc.authorize(self.store, sid, tool, arguments):
            return {"success": False, "result": {"ok": False, "refused": "not_a_phone_request"}}
        waiter = {"sid": sid, "event": threading.Event(), "result": None}
        # One inbox item per step: the source is unique per (delegation, tool).
        source = "bidi-phone:" + did + ("" if tool != "phone_act" else ":act")
        inbox_id = self.store.publish("", tool, arguments, sid=sid, source=source)
        with self.lock:
            self.waiters[inbox_id] = waiter
        try:
            waiter["event"].wait(self.phone_timeout)
        finally:
            with self.lock:
                self.waiters.pop(inbox_id, None)
        return waiter["result"]

    def phone(self, call, did, route, marks, goal=""):
        tool, started = route["tool"], time.time()
        if tool == "phone_do":
            self.escalator.warm()
        result = self.phone_call(call.sid, did, tool, route["arguments"])
        marks["phone_ms"] = round((time.time() - started) * 1000, 1)
        inner = result.get("result") if isinstance(result, dict) and isinstance(result.get("result"), dict) else {}
        if tool == "phone_do" and inner.get("status") == "choose":
            cands = pc.candidates_of(inner)
            decision, trail = self.escalator.decide(goal or route["arguments"].get("goal", ""), cands)
            marks["tier0"] = inner.get("decision")
            marks["tiers"] = trail
            if decision is None:
                names = [c["label"] for c in cands[:3]]
                ask = ("I'm not sure which you mean: " + ", ".join(names[:-1]) + " or " + names[-1] + "?") if len(names) > 1 \
                    else "I couldn't find that on the screen."
                self.finish(call, did, ask, "ask_owner", marks)
                return
            marks["decided"] = decision
            started = time.time()
            tool, result = "phone_act", self.phone_call(call.sid, did, "phone_act", {"id": decision["id"]})
            marks["act_ms"] = round((time.time() - started) * 1000, 1)
            inner = result.get("result") if isinstance(result, dict) and isinstance(result.get("result"), dict) else {}
        elif tool == "phone_do":
            marks["tier0"] = inner.get("decision")
        if inner.get("status") == "confirm_required" and isinstance(inner.get("target"), dict):
            self.confirms.hold(call.sid, inner["target"])
        if tool in {"phone_do", "phone_act", "phone_navigation"}:
            text = pc.speak(tool, inner if result else None)
        else:
            text = describe_phone_result(tool, result)
        status = "completed" if result else "unconfirmed"
        if inner.get("status") == "done" and not inner.get("landed"):
            status = "not_landed"
        self.finish(call, did, text, status, marks)

    def lane_for(self, text):
        """(Hermes client, extra instructions): the phone session for Android system work."""
        if self.phone_hermes is not None and (pc.phone_intent(text) or ps.system_hint(text)):
            serialno = os.environ.get("Z0LIVE_PHONE_SERIALNO") or "the paired phone's serial"
            return self.phone_hermes, PHONE_LANE.format(serialno=serialno), "phone"
        return self.hermes, "", "voice"

    def work(self, call, did, text, tools, marks):
        with self.lock:
            active = self.active.get(call.sid)
        if active and active.get("hermes", self.hermes).steer(active["run_id"], text):
            with self.lock:
                # The newest delegation receives the combined final answer.
                if self.active.get(call.sid) is active:
                    superseded = active["delegation_id"]
                    active["delegation_id"] = did
                else:
                    superseded = None
            if superseded:
                self.save(superseded, status="merged")
                self._show(superseded, "merged")
            marks["steered"] = time.time()
            self.save(did, run_id=active["run_id"], status="steered", marks=marks)
            return
        hermes, extra, lane = self.lane_for(text)
        marks["lane"] = lane
        run_id = hermes.start(self.request(call.sid, text),
                              backend_instructions(call.sid, tools) + extra,
                              self.idem_prefix + did[-200:])
        marks["run_started"] = time.time()
        active = {"run_id": run_id, "delegation_id": did, "hermes": hermes}
        with self.lock:
            self.active[call.sid] = active
        self.save(did, run_id=run_id, status="running", marks=marks)
        sent, last = 0, ""
        for event in hermes.events(run_id):
            name = event.get("event", "")
            note = ""
            if name in {"message.interim", "assistant.commentary"}:
                note = str(event.get("text") or "").strip()
            elif name == "tool.started":
                note = ("Using " + str(event.get("tool") or "a tool") + ": "
                        + str(event.get("preview") or "")[:160]).strip()
            if note and note != last and sent < MAX_COMMENTARY and not call.closed.is_set():
                last = note
                sent += 1
                marks.setdefault("first_commentary", time.time())
                call.append(active["delegation_id"], note[:600], "commentary")
            if name.startswith("run.") and name not in {"run.started", "run.queued"}:
                break
        run = self.await_terminal(run_id, hermes=hermes)
        with self.lock:
            still_active = self.active.get(call.sid) is active
            if still_active:
                self.active.pop(call.sid, None)
        if not still_active:
            return  # cancelled by the owner: never speak a stale result
        status = run.get("status")
        output = run.get("output") or run.get("final_response") or ""
        if not isinstance(output, str):
            output = dumps(output)
        if status == "completed" and output.strip():
            self.finish(call, active["delegation_id"], output.strip(), "completed", marks)
        else:
            self.finish(call, active["delegation_id"],
                        f"That work ended as {status or 'unknown'} without a result.",
                        status or "failed", marks)

    def await_terminal(self, run_id, deadline=3600.0, hermes=None):
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            try:
                run = (hermes or self.hermes).status(run_id)
            except RuntimeError:
                run = {}
            if run.get("status") in {"completed", "failed", "cancelled", "interrupted"}:
                return run
            time.sleep(0.4)
        return {"status": "timeout"}
