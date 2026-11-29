"""Mid-call primary actor handoff: "switch to grok_voice", the reverse, and Grok preset changes.

The owner's standalone, finalized words on a single-voice phone call replace the call's PRIMARY voice provider
(GPT-Live <-> Grok Voice, or one Grok preset for another). It is not a guest join/remove: the Call object, the
handset peer and its RTP clock (subscription_leg.Speaker), the request ledger, lane bindings, approvals and the
floor all stay as they are. Make-before-break:

1. prewarm a candidate with muted input (it hears silence / nothing) and unrouted output;
2. wait until it is ready (Grok: session.updated; GPT-Live: data channel + first media frame + connected peer);
3. wait for a quiet turn boundary, re-check the call still allows a switch;
4. seed it with the persona and a bounded recap + request-ledger pointers (never the call brief, the guest
   snapshot or anything from an unbound turn);
5. cut the phone's output over, make the candidate the call's provider, request ONE spoken confirmation in the
   new voice, then retire the old provider (inactive first, so its late callbacks never reach the call);
6. only after a successful cutover, save the requested default the existing way: lanes.voice.actor (as
   `z0live engine`) for an actor switch, voices.json (voice_prefs) grok preset for a preset change.

A failed candidate leaves the old provider, the lanes file and voices.json untouched. Opt-in with
Z0LIVE_MIDCALL_ACTOR_SWAP=1; any other mode (guest/duplex/passthru, muted, approvals pending, a Grok call opened
without the swappable audio path) fails closed with a spoken "nothing changed".
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time

import grok_leg
import voice_prefs
from call_trace import context_sent

ENV = "Z0LIVE_MIDCALL_ACTOR_SWAP"
ACTORS = {"gpt-live": "voice_plan", "grok": "grok_voice"}  # engine -> z0live.lanes.v1 lanes.voice.actor
NAMES = {"gpt-live": "GPT-Live", "grok": "Grok Voice"}
CONFIRM = "This is the new voice."
TIMEOUT = 20.0  # Grok mints a client secret through the Hermes runtime first (seconds, not milliseconds)
QUIET = 0.35  # seconds of silence both ways before a cutover
RECAP_CHARS = 3200
LEDGER_ITEMS = 12
GROK_LEG = grok_leg.GrokLeg  # factory, replaced by the replay tests (no network)
DESKTOP = os.environ.get("Z0LIVE_DESKTOP", "")  # mobile_live sets its resolved z0live desktop path here

_LEAD = r"(?:(?:hey|ok(?:ay)?|so),? )?(?:(?:can|could|would|will) you )?(?:please,? )?(?:let's )?"
_END = r"(?: now| instead| please)?[.!?]*"
_GROK = r"(?:grok(?:[ _-]?voice)?|x ?ai(?: voice)?)"
_GPT = r"(?:gpt[ _-]?live|voice[ _-]?plan|chat ?gpt|gpt|open ?ai)(?: voice)?"
SWITCH = re.compile(_LEAD + r"(?:(?:switch|swap|change|go|move)(?: (?:back|over))? to|use|go back to|back to)"
                    r" (?:the )?(?:(?P<grok>" + _GROK + r")|(?P<gpt>" + _GPT + r"))" + _END)


def enabled() -> bool:
    return os.environ.get(ENV) == "1"


def parse(text) -> str | None:
    """Finalized owner words -> the engine a standalone actor switch names ('grok' / 'gpt-live'), else None.
    Next-call wording, hypotheticals, negations and long turns are not live switches."""
    if not isinstance(text, str) or len(text) > 120:
        return None
    t = " ".join(text.replace("\u2019", "'").split()).lower()
    if (not t or len(t.split()) > 10 or re.search(r"\bnext call\b", t) or voice_prefs.HYPOTHETICAL.search(t)
            or voice_prefs.NEGATED_CHANGE.search(t)):
        return None
    m = SWITCH.fullmatch(t)
    if not m:
        return None
    return "grok" if m["grok"] else "gpt-live"


def plan(text, current: str) -> dict | None:
    """What the owner's words ask of the primary on a call running `current`: {kind, engine, voice, cmd} or None.
    `actor`: switch engine, keeping that engine's saved preset. `preset`: another Grok preset on a Grok call.
    GPT-Live preset changes stay with mobile_live.maybe_voice_swap; none of this guesses an engine from a name."""
    engine = parse(text)
    if engine:
        return {"kind": "actor", "engine": engine, "voice": voice_prefs.voice(engine), "cmd": None}
    if current != "grok" or re.search(r"\bnext call\b", str(text), re.I):
        return None
    cmd = voice_prefs.command(text)
    if not cmd or cmd["kind"] != "set" or not set(cmd) <= {"kind", "name", "desc"}:
        return None
    target = voice_prefs.pick(cmd, "grok")
    if not target:
        return None
    # Save only the Grok preset: a description ("a deeper voice") must not rewrite the other engines' voices.
    return {"kind": "preset", "engine": "grok", "voice": target, "cmd": {"kind": "set", "name": target}}


def save_actor(engine: str, path=None):
    """lanes.voice.actor := engine, exactly as `z0live engine <name>` writes it (validated, atomic). Nothing else
    in the lanes config changes. Refuses (ValueError) when the current file does not validate: writing then would
    replace the owner's lanes with the defaults."""
    if DESKTOP and DESKTOP not in sys.path:
        sys.path.insert(0, DESKTOP)
    from z0live_desktop import lanes as lanes_mod

    store = lanes_mod.Lanes(path)
    current = store.get()
    if store.issues:
        raise ValueError("lanes config does not validate; not rewriting it")
    if current["lanes"]["voice"]["actor"] == ACTORS[engine]:
        return None
    cfg = json.loads(json.dumps(current))
    cfg["lanes"]["voice"]["actor"] = ACTORS[engine]
    cfg["revision"] = cfg["revision"].split("+voice-")[0] + "+voice-" + engine
    return lanes_mod.write(cfg, path)


# ------------------------------------------------------------------------------------------------ the call side
def current_engine(call) -> str:
    return "grok" if call.leg else "gpt-live"


def current_voice(call) -> str:
    return call.leg.voice if call.leg else call.primary_voice


def swappable(call) -> bool:
    """The call's primary output runs through a Speaker and its microphone through a relay (the shape a provider
    can be replaced under). GPT-Live calls always are; a Grok call is when it opened with the flag on."""
    return bool(call.microphone and call.primary_audio)


def allowed(call) -> bool:
    return (call.owner_features_allowed() and not call.closed and not call.guest and not call.duplex
            and not call.passthru and not call.muted and not call.approvals
            and time.monotonic() >= call.approval_quiet_until and swappable(call))


def ledger_pointers(call) -> str:
    items = [(did, item) for did, item in list(call.item_of.items())[-LEDGER_ITEMS:] if item]
    if not items:
        return ""
    spoken = call.__dict__.get("spoken_for", {})
    return "Request ledger pointers (reference only; never read aloud or restart):\n" + "\n".join(
        f"{item}: {call.hermes_path.get(did, 'call request')}; "
        f"{'already delivered a line' if spoken.get(did) else 'no line delivered yet'}" for did, item in items)


def seed_text(call) -> tuple[str, str]:
    """(persona, recap): the persona with the owner's saved delivery rules, and the bounded continuation note."""
    persona = call.voice_persona()
    if note := voice_prefs.persona_note():
        persona += "\n" + note
    recap = call.call_recap(call.protocol)[-RECAP_CHARS:]  # protocol.exchanges is already the last 8 turns
    summary = ("Continuing the same call with a new voice. This is a recap, not a new request. Stay silent until "
               "the owner speaks again; do not repeat prior actions or answers.\n" + recap)
    if pointers := ledger_pointers(call):
        summary += "\n" + pointers
    return persona, summary


def busy(call, mic) -> bool:
    p, now = call.protocol, time.monotonic()
    return bool(p.user_open or p.assistant_open or call.approvals
                or now - max(call.handed_at, call.input_loud_at, call.output_loud_at) < QUIET
                or mic[1].level.on is not None)


def reset_turn_state(protocol):
    """The provider's turn ids and open turns belong to the retired transport, not to the call."""
    protocol.seen.clear()
    protocol.turn_text.update(user="", assistant="")
    protocol.last_user = protocol.last_delegation = ""
    protocol.user_open = protocol.assistant_open = False
    protocol.preference_turn = ""


class GrokCandidate:
    engine = "grok"

    def __init__(self, call, voice):
        self.call, self.voice = call, voice
        self.leg = GROK_LEG(call, call.voice_persona(), voice_name=voice, active=False)

    async def prewarm(self):
        self.leg.attach(self.call.subscribe_mic())  # muted: pump() drops every frame while inactive
        await self.leg.start()
        ready = asyncio.ensure_future(self.leg.ready_event.wait())
        ended = asyncio.ensure_future(self.leg.ended.wait())
        try:
            await asyncio.wait({ready, ended}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel(), ended.cancel()
        if not self.leg.ready:
            raise RuntimeError("Grok candidate closed before ready: " + (self.leg.failure or "socket ended"))

    def live(self) -> bool:
        ws = self.leg.ws
        return bool(self.leg.ready and ws is not None and not ws.closed and not self.leg.ended.is_set())

    async def seed(self, persona, summary):
        # Instructions already carry the persona (start()); the saved delivery rules and the recap go in as
        # system items, which start no response on their own.
        for part in self.call.brief_events(persona + "\n\n" + summary):
            await self.leg.note(part["content"][0]["text"])

    def cutover(self):
        call = self.call
        self.leg.activate()
        call.leg = self.leg
        call.primary_audio.source = self.leg.output
        while call.to_provider:  # events the old transport never took (it was not ready): the new voice gets them
            event, turn_id = call.to_provider.popleft()
            self.leg.outbound(event, turn_id)

    async def close(self):
        self.leg.active = False
        await self.leg.close()


class GptCandidate:
    engine = "gpt-live"

    def __init__(self, call, voice):
        self.call, self.voice = call, voice
        self.sub = call.new_subscription()  # inactive: Microphone sends silence, output is drained

    async def prewarm(self):
        call = self.call
        self.sub.attach(call.subscribe_mic())
        await call.start_provider(self.sub.peer, call.voice_persona(), self.voice)
        await self.sub.ready.wait()
        await self.sub.media_ready.wait()
        while self.sub.peer.connectionState in ("new", "connecting"):
            await asyncio.sleep(.02)

    def live(self) -> bool:
        s = self.sub
        return bool(s.output and s.output.readyState == "live" and s.peer.connectionState == "connected"
                    and s.channel.readyState == "open")

    async def seed(self, persona, summary):
        for event in self.call.brief_events(persona) + self.call.brief_events(summary):
            self.sub.channel.send(json.dumps(event))
            context_sent(self.call.trace, event, 0)

    def cutover(self):
        call = self.call
        placeholder = call.subscription  # a Grok call's idle leg, or a GPT leg retired by an earlier switch
        placeholder.active = False
        call.leg = None
        call.subscription = self.sub
        self.sub.activate()
        call.primary_audio.source = self.sub.output
        call.primary_voice = self.voice
        call.flush(call.provider_dc, call.to_provider)
        call.spawn(placeholder.close())
        call.spawn(call.renew_subscription())  # GPT-Live sessions expire; a Grok call had no renewal timer

    async def close(self):
        await self.sub.close()


def retire_current(call):
    """Mark the running provider inactive (its callbacks stop reaching the call) and return its closer."""
    if call.leg:
        old = call.leg
        old.active = False
        return old.close
    old = call.subscription
    old.active = False
    return old.close


async def handoff(call, step: dict, began: float) -> dict:
    """Prewarm -> ready -> quiet boundary -> seed -> cutover -> confirm -> retire. Raises on any failure before the
    cutover, with the old provider still active. Returns timing marks (seconds since `began`)."""
    mic = call.microphone
    marks = {}
    candidate = (GrokCandidate if step["engine"] == "grok" else GptCandidate)(call, step["voice"])
    retire = None
    try:
        await candidate.prewarm()
        marks["ready"] = time.monotonic() - began
        call.trace("actor.candidate_ready", engine=step["engine"], voice=step["voice"], ms=round(marks["ready"] * 1000))
        deadline = began + TIMEOUT - 1
        while not call.closed and time.monotonic() < deadline and busy(call, mic):
            await asyncio.sleep(.02)
        if busy(call, mic):
            raise TimeoutError("No quiet turn boundary")
        if not allowed(call):
            raise RuntimeError("Call no longer allows a voice switch")
        if not candidate.live():
            raise RuntimeError("Candidate voice transport is not live")
        persona, summary = seed_text(call)
        await candidate.seed(persona, summary)
        if not candidate.live() or busy(call, mic) or not allowed(call):
            raise RuntimeError("Call changed while the candidate was seeded")
        # Cutover: nothing awaits between retiring the old provider and routing the new one.
        before = current_engine(call)
        retire = retire_current(call)
        reset_turn_state(call.protocol)
        candidate.cutover()
        while call.protocol.deferred:
            call.protocol.release(*call.protocol.deferred.pop(0))
        call.engine = candidate.engine
        marks["cutover"] = time.monotonic() - began
        call.trace("actor.swapped", kind=step["kind"], frm=before, to=candidate.engine, voice=step["voice"],
                   recap_turns=len(call.protocol.exchanges), ms=round(marks["cutover"] * 1000))
        call.speak_for(None, CONFIRM)
        return marks
    finally:
        loser = retire if retire is not None else candidate.close
        try:
            await asyncio.shield(loser())
        except Exception as exc:  # noqa: BLE001 - a retirement error never undoes a finished cutover
            call.trace("actor.retire_failed", error=type(exc).__name__)


async def run(call, text: str, step: dict):
    """One finalized owner command: hand off under the call's swap lock, then save the default it asked for."""
    began = time.monotonic()
    try:
        async with asyncio.timeout(TIMEOUT):
            async with call.voice_swap_lock:
                marks = await handoff(call, step, began)
    except Exception as exc:  # noqa: BLE001 - every failure leaves the old voice on and nothing saved
        call.counts["actor_swap_failed"] += 1
        call.trace("actor.swap_failed", engine=step["engine"], voice=step["voice"], error=type(exc).__name__,
                   detail=str(exc)[:200])
        call.speak_for(None, "I couldn't switch voices. Nothing changed.")
        return None
    call.counts["actor_swapped"] += 1
    try:
        if step["kind"] == "actor":
            written = await asyncio.to_thread(save_actor, step["engine"])
            if os.environ.get("HERMES_VOICE_ENGINE", "").strip():
                call.trace("actor.save_overridden", by="HERMES_VOICE_ENGINE")
            call.trace("actor.saved", actor=ACTORS[step["engine"]], wrote=bool(written))
        else:
            await asyncio.to_thread(voice_prefs.apply, text, "grok", by="voice:" + call.id[-8:], cmd=step["cmd"])
            call.trace("actor.saved", grok_voice=step["voice"])
    except Exception as exc:  # noqa: BLE001 - the live switch stands; only the default failed
        call.trace("actor.save_failed", error=type(exc).__name__, detail=str(exc)[:200])
        call.speak_for(None, "I couldn't save that as the default for the next call.")
    return marks


def maybe_start(call, text) -> bool:
    """mobile_live hook for one finalized owner turn. True when these words were a primary switch (handled)."""
    if not enabled() or not call.owner_features_allowed():
        return False  # off, or a guest's words: never a cross-provider context
    step = plan(text, current_engine(call))
    if not step:
        return False
    if not allowed(call):
        call.trace("actor.swap_unsupported", engine=step["engine"], swappable=swappable(call))
        call.speak_for(None, "I can't switch the live voice on this call. Nothing changed.")
        return True
    if step["engine"] == current_engine(call) and step["voice"] == current_voice(call):
        call.speak_for(None, f"You're already hearing {NAMES[step['engine']]}"
                             + (f", {step['voice'].capitalize()}." if step["engine"] == "grok" else "."))
        return True
    if call.voice_swap_task and not call.voice_swap_task.done():
        call.speak_for(None, "A voice switch is already in progress.")
        return True
    call.voice_swap_task = call.spawn(run(call, text, step))
    return True
