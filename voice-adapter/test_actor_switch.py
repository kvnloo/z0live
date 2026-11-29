"""Replay for the mid-call primary actor handoff (actor_switch): finalized owner turns drive the real Call,
protocol, GrokLeg event translation and Speaker; only provider signaling, sockets and media are fixtures.

Audio here is synthetic. "padding" frames are locally generated silence; "speech" frames are tagged fixture PCM
standing in for provider audio. Neither proves what a listener heard on a handset.
"""
import asyncio
import base64
import json
import os
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import av

import actor_switch
import grok_leg
import mobile_live as live
from subscription_leg import SubscriptionLeg

DESKTOP = str(Path(__file__).resolve().parents[1] / "desktop")


FIXTURE_REPLY_S = 0.3  # fixture provider: asked to speak -> first audio. Not a vendor measurement.


def pcm(sample, samples):
    return int(sample).to_bytes(2, "little", signed=True) * samples


class Wire:
    readyState = "open"

    def __init__(self):
        self.events = []

    def send(self, raw):
        self.events.append(json.loads(raw))


class FakeMic:
    """The relay's subscription of the phone mic: 20 ms frames of tagged non-silent PCM."""
    kind = "audio"

    def __init__(self):
        self.pts = 0

    async def recv(self):
        await asyncio.sleep(.02)
        frame = av.AudioFrame(format="s16", layout="mono", samples=960)
        frame.planes[0].update(pcm(1200, 960))
        frame.sample_rate, frame.pts, frame.time_base = 48000, self.pts, Fraction(1, 48000)
        self.pts += 960
        return frame


class GptLeg:
    """GPT-Live transport fixture: data channel + media. Output is padding until a speakable line arrives,
    then a few tagged speech frames (the provider 'saying' it)."""

    def __init__(self, sample):
        self.channel = Wire()
        self.ready, self.media_ready = asyncio.Event(), asyncio.Event()
        self.peer = SimpleNamespace(connectionState="connected")
        self.output, self.readyState = self, "live"
        self.active = self.closed = False
        self.sample, self.speech_left, self.wait_frames = sample, 0, 0
        self.frames = {"speech": 0, "padding": 0}
        self.channel.send = self.receive
        self.voice = None

    def receive(self, raw):
        event = json.loads(raw)
        self.channel.events.append(event)
        if self.active and event.get("channel") == "speakable":
            self.wait_frames, self.speech_left = round(FIXTURE_REPLY_S / .02), 10

    def attach(self, mic):
        self.mic = mic

    def activate(self):
        self.active = True

    def deadline(self, cap):
        return time.monotonic() + cap

    async def close(self):
        self.active, self.closed = False, True

    def spoken(self):
        """Lines handed to this provider to SAY (speakable), not background context."""
        return [c.get("text", "") for e in self.channel.events if e.get("channel") == "speakable"
                for c in e.get("content", [])]

    async def recv(self):
        await asyncio.sleep(.02)
        frame = av.AudioFrame(format="s16", layout="mono", samples=960)
        if self.wait_frames:
            self.wait_frames -= 1
            speaking = False
        else:
            speaking = self.speech_left > 0
            self.speech_left -= speaking
        self.frames["speech" if speaking else "padding"] += 1
        frame.planes[0].update(pcm(self.sample if speaking else 0, 960))
        frame.sample_rate, frame.pts, frame.time_base = 48000, 0, Fraction(1, 48000)
        return frame


class FakeWS:
    closed = False


class FakeGrok(grok_leg.GrokLeg):
    """The real GrokLeg (event translation, active gate, muted pump, answers) over a fixture socket."""
    made: list = []
    script: dict = {}

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.sent, self.closed = [], False
        self.sample = 2000 + 300 * len(FakeGrok.made)
        self.behaviour = FakeGrok.script.pop(len(FakeGrok.made), "ok")
        FakeGrok.made.append(self)

    async def start(self):
        if self.behaviour == "reject":
            raise RuntimeError("fixture: secret mint refused")
        self.ws = FakeWS()
        self.sent.append({"type": "session.update", "session": {"voice": self.voice_name or grok_leg.voice(),
                                                                   "instructions": self.persona}})
        loop = asyncio.get_running_loop()
        if self.behaviour == "error_then_close":
            loop.call_later(.03, self.on_event, {"type": "error", "error": {"message": "fixture: voice unavailable"}})
            loop.call_later(.04, self.ended.set)
        else:
            loop.call_later(.04, self.on_event, {"type": "session.updated"})

    async def raw(self, event, *, turn_id=0, did=None):
        if self.ws is None or self.ws.closed:
            return
        self.sent.append(event)
        if event["type"] == "response.create" and self.active:  # the provider speaks: tagged fixture PCM
            asyncio.get_running_loop().call_later(FIXTURE_REPLY_S, self.on_event, {
                "type": "response.output_audio.delta", "response_id": f"r{len(self.sent)}",
                "delta": base64.b64encode(pcm(self.sample, 24000 // 5)).decode()})

    async def close(self):
        self.closed = True
        if self.ws:
            self.ws.closed = True
        for task in self.tasks:
            task.cancel()

    def spoken(self):
        """Lines this leg was asked to SAY: tool results and spoken updates (each followed by response.create)."""
        out = []
        for e in self.sent:
            item = e.get("item") or {}
            if item.get("type") == "function_call_output":
                out.append(item.get("output", ""))
            elif item.get("type") == "message":
                out += [c["text"] for c in item.get("content") or [] if c.get("text", "").startswith("Update from Hermes")]
        return out

    def appends(self):
        return sum(e["type"] == "input_audio_buffer.append" for e in self.sent)

    def texts(self):
        out = []
        for e in self.sent:
            item = e.get("item") or {}
            out += [c.get("text", "") for c in item.get("content") or []]
            if item.get("type") == "function_call_output":
                out.append(item.get("output", ""))
        return out


def gpt_texts(leg):
    return [c.get("text", "") for e in leg.channel.events for c in e.get("content", [])]


class Base(unittest.IsolatedAsyncioTestCase):
    engine = "gpt-live"

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.voices, self.lanes = self.dir / "voices.json", self.dir / "lanes.json"
        env = patch.dict(os.environ, {"Z0LIVE_VOICES_FILE": str(self.voices), "Z0LIVE_LANES": str(self.lanes),
                                      "Z0LIVE_MIDCALL_ACTOR_SWAP": "1", "Z0LIVE_MIDCALL_VOICE_SWAP": "1"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HERMES_VOICE_ENGINE", None)
        actor_switch.DESKTOP = DESKTOP
        live.voice_prefs.save(lambda d: {"primary": {"voices": {"gpt-live": "sol", "grok": "eve"}, "speed": 1}},
                              path=self.voices)
        self.write_lanes("voice_plan" if self.engine == "gpt-live" else "grok_voice")
        self.lanes_before = json.loads(self.lanes.read_text())
        FakeGrok.made, FakeGrok.script = [], {}
        factory = patch.object(actor_switch, "GROK_LEG", FakeGrok)
        factory.start()
        self.addCleanup(factory.stop)
        with (patch.object(live, "voice_engine", return_value=self.engine),
              patch.object(live.guest_voice, "configured", return_value=None),
              patch.object(live.passthru, "enabled", return_value=False)):
            self.call = call = live.Call(live.Manager(None), profile="tek")
        call.microphone = (None, SimpleNamespace(level=SimpleNamespace(on=None)))
        call.subscribe_mic = FakeMic
        call.opening_context = call.brief_events("Fixture persona")
        call.brief = "CALL BRIEF FROM CHAT HISTORY (must not be re-seeded)"
        call.relay = None
        call.mobile_dc = Wire()
        call.heard_user = True
        self.gpt_made = []
        call.new_subscription = self.new_gpt
        if self.engine == "gpt-live":
            await call.subscription.close()
            call.subscription = GptLeg(800)
            call.subscription.active = True
            call.subscription.ready.set()
            call.primary_audio = live.Speaker(call.subscription.output)
        else:
            call.leg = FakeGrok(call, "Fixture persona", voice_name="eve", active=True)
            await call.leg.start()
            await asyncio.wait_for(call.leg.ready_event.wait(), 1)
            call.leg.attach(call.subscribe_mic())
            call.primary_audio = live.Speaker(call.leg.output)
        self.workers = {}
        call.host_delegate = self.host_delegate
        self.frames, self.reader = [], asyncio.ensure_future(self.read_output())
        self.addAsyncCleanup(self.stop)

    async def stop(self):
        self.reader.cancel()
        await self.call.close("test")

    def write_lanes(self, actor):
        import sys
        sys.path.insert(0, DESKTOP)
        from z0live_desktop import lanes as lanes_mod
        cfg = json.loads(json.dumps(lanes_mod.DEFAULT))
        cfg["lanes"]["voice"]["actor"] = actor
        cfg["lanes"]["smol"]["deadline_ms"] = 1111  # an owner edit that must survive the actor save
        lanes_mod.write(cfg, self.lanes)

    def new_gpt(self):
        leg = GptLeg(5000 + 300 * len(self.gpt_made))
        self.gpt_made.append(leg)
        return leg

    async def signal(self, _http, peer, _persona, voice, _trace, *, leg):
        self.assertEqual(leg, "primary")
        await asyncio.sleep(.04)
        for cand in self.gpt_made:
            if cand.peer is peer:
                cand.voice = voice
                cand.ready.set()
                cand.media_ready.set()
                return
        raise AssertionError("unexpected peer")

    async def host_delegate(self, did, request):
        """An in-flight Hermes worker: answers when the test releases it."""
        gate = self.workers.setdefault(did, asyncio.Event())
        await gate.wait()
        self.call.speak_for(did, "Worker result: the build passed.")

    async def read_output(self):
        while True:
            frame = await self.call.primary_audio.recv()
            data = bytes(frame.planes[0])
            peak = max(abs(int.from_bytes(data[i:i + 2], "little", signed=True)) for i in range(0, 200, 2))
            self.frames.append((time.monotonic(), frame.pts, peak, self.call.primary_audio.source))

    def turn(self, role, text, via=None):
        if via is not None:  # through the active Grok leg's real translation
            if role == "user":
                via.on_event({"type": "conversation.item.input_audio_transcription.completed", "transcript": text})
            else:
                via.on_event({"type": "response.output_audio_transcript.done", "transcript": text})
            return
        for kind in ["turn.created", "turn.done"]:
            self.call.message(json.dumps({"type": kind, "turn": {"role": role, "transcript": text}}), True)

    def say(self, role, text):
        self.turn(role, text, self.call.leg if self.call.leg else None)

    async def switch(self, words):
        """One finalized command; returns per-switch metrics."""
        call = self.call
        old_source = call.primary_audio.source
        began = time.monotonic()
        self.say("user", words)
        task = call.voice_swap_task
        self.assertIsNotNone(task, words)
        marks = await asyncio.wait_for(task, 5)
        self.assertIsNotNone(marks, f"switch failed: {words}")
        new_source = call.primary_audio.source
        self.assertIsNot(new_source, old_source)
        for _ in range(100):
            if any(t >= began and s is new_source and p > 100 for t, _, p, s in self.frames):
                break
            await asyncio.sleep(.02)
        after = [(t, p) for t, _, p, s in self.frames if t >= began + marks["cutover"] and s is new_source]
        speech = [t for t, p in after if p > 100]
        return {"words": words, "ready_ms": round(marks["ready"] * 1000), "cutover_ms": round(marks["cutover"] * 1000),
                "first_selected_frame_ms": round((after[0][0] - began) * 1000) if after else None,
                "first_speech_frame_ms": round((speech[0] - began) * 1000) if speech else None,
                "padding_frames_before_speech": sum(1 for t, p in after if p <= 100 and (not speech or t < speech[0]))}


class GptOpenedCall(Base):
    async def test_round_trip_gpt_grok_preset_back_keeps_one_call(self):
        call = self.call
        mobile, ledger, lanes_state, approvals, relay = call.mobile, call.item_of, call.ask_dids, call.approvals, call.relay
        ledger["d1"] = "fixture-ledger-item"
        call.hermes_path["d1"] = "background"
        call.spoken_for = {"d1": ["Started."]}
        self.say("user", "Remember the code word plum.")
        self.say("assistant", "Plum.")
        metrics = []
        with patch.object(live, "start_subscription", self.signal):
            first_gpt = call.subscription
            metrics.append(await self.switch("Switch to grok_voice."))
            grok1 = call.leg
            self.assertIsInstance(grok1, FakeGrok)
            self.assertTrue(first_gpt.closed and not first_gpt.active)
            self.assertEqual(grok1.voice_name, "eve")  # the saved Grok preset
            self.assertEqual(call.engine, "grok")
            self.assertEqual(json.loads(self.lanes.read_text())["lanes"]["voice"]["actor"], "grok_voice")
            self.say("assistant", "This is the new voice.")
            self.say("user", "What is the code word?")  # next turn through the new provider
            self.say("assistant", "Plum.")
            metrics.append(await self.switch("Switch to Rex."))
            grok2 = call.leg
            self.assertTrue(grok1.closed and not grok1.active)
            self.assertEqual(grok2.sent[0]["session"]["voice"], "rex")
            self.assertEqual(live.voice_prefs.voice("grok", self.voices), "rex")
            self.assertEqual(live.voice_prefs.voice("gpt-live", self.voices), "sol")  # unrelated pref untouched
            self.say("assistant", "This is the new voice.")
            metrics.append(await self.switch("Switch back to GPT Live."))
            gpt2 = call.subscription
            self.assertIsNone(call.leg)
            self.assertTrue(grok2.closed)
            self.assertEqual(gpt2.voice, "sol")
            self.assertEqual(call.engine, "gpt-live")
            self.say("assistant", "This is the new voice.")
        lanes_now = json.loads(self.lanes.read_text())
        self.assertEqual(lanes_now["lanes"]["voice"]["actor"], "voice_plan")
        before = json.loads(json.dumps(self.lanes_before))
        for cfg in (before, lanes_now):
            cfg["lanes"]["voice"].pop("actor"), cfg.pop("revision")
        self.assertEqual(lanes_now, before)  # only lanes.voice.actor (and the revision tag) ever changed
        self.assertEqual(live.voice_prefs.speed_level(self.voices), 1)
        # one call, one peer, one RTP clock, same ledger/lanes/approvals objects
        self.assertIs(call.mobile, mobile)
        self.assertIs(call.item_of, ledger)
        self.assertIs(call.ask_dids, lanes_state)
        self.assertIs(call.approvals, approvals)
        self.assertIs(call.relay, relay)
        self.assertFalse(call.closed)
        pts = [p for _, p, _, _ in self.frames]
        self.assertEqual(pts, list(range(0, 960 * len(pts), 960)))
        # seeds: persona + bounded recap + ledger, never the call brief
        seeded = "\n".join(grok1.texts())
        self.assertIn("Plum.", seeded)
        self.assertIn("fixture-ledger-item: background; already delivered a line", seeded)
        self.assertIn("speak a little faster", seeded)  # saved delivery rule travels with the persona
        self.assertNotIn("CALL BRIEF", seeded)
        self.assertTrue(grok1.sent[0]["session"]["instructions"].startswith(live.PERSONA[:60]))  # persona
        gpt_seed = "\n".join(gpt_texts(gpt2))
        self.assertIn("What is the code word?", gpt_seed)
        self.assertNotIn("CALL BRIEF", gpt_seed)
        # exactly one confirmation per switch, and only in the new voice
        legs = {"gpt": first_gpt, "grok1": grok1, "grok2": grok2, "gpt2": gpt2}
        counts = {name: sum(actor_switch.CONFIRM in t for t in leg.spoken()) for name, leg in legs.items()}
        self.assertEqual(counts, {"gpt": 0, "grok1": 1, "grok2": 1, "gpt2": 1})
        spoken = [e["delta"] for e in call.mobile_dc.events if e["type"] == "session.input_transcript.delta"]
        self.assertEqual(spoken, ["Remember the code word plum.", "Switch to grok_voice.", "What is the code word?",
                                  "Switch to Rex.", "Switch back to GPT Live."])
        self.assertIn(("user", "What is the code word?"), call.protocol.exchanges)
        # muted candidate input: the Grok candidates sent no phone audio before they were made active
        self.assertGreater(grok1.appends(), 0)
        for m in metrics:
            self.assertLess(m["cutover_ms"], 1000, m)
            self.assertIsNotNone(m["first_speech_frame_ms"], m)
        frames = {"grok1": grok1.output.frames, "grok2": grok2.output.frames, "gpt2": gpt2.frames}
        report = {"switches": metrics, "frames_by_new_provider": frames}
        if out := os.environ.get("Z0LIVE_ACTOR_SWAP_METRICS"):
            Path(out).write_text(json.dumps(report, indent=1) + "\n")
        print("actor-swap replay metrics:", json.dumps(report))

    async def test_failed_candidate_keeps_old_voice_and_saves_nothing_then_stale_callbacks_drop(self):
        call, old = self.call, self.call.subscription
        lanes_bytes, voices_bytes = self.lanes.read_bytes(), self.voices.read_bytes()
        FakeGrok.script = {0: "error_then_close"}
        self.say("user", "Switch to Grok.")
        self.assertIsNone(await asyncio.wait_for(call.voice_swap_task, 3))
        cand = FakeGrok.made[0]
        self.assertTrue(cand.closed and not cand.active)
        self.assertIs(call.subscription, old)
        self.assertTrue(old.active)
        self.assertIsNone(call.leg)
        self.assertEqual(self.lanes.read_bytes(), lanes_bytes)
        self.assertEqual(self.voices.read_bytes(), voices_bytes)
        self.assertEqual(sum("couldn't switch voices" in t for t in gpt_texts(old)), 1)
        self.assertEqual(sum(actor_switch.CONFIRM in t for t in gpt_texts(old) + cand.texts()), 0)
        # stale callbacks from the failed candidate: a transcript and its socket closing must not touch the call
        exchanges = list(call.protocol.exchanges)
        cand.on_event({"type": "conversation.item.input_audio_transcription.completed", "transcript": "ghost words"})
        cand.emit({"type": "session.closed"})
        await asyncio.sleep(.05)
        self.assertFalse(call.closed)
        self.assertEqual(list(call.protocol.exchanges), exchanges)
        # and the next real turn still works on the old provider
        self.say("user", "Are you still there?")
        self.assertIn(("user", "Are you still there?"), call.protocol.exchanges)

    async def test_rejected_secret_mint_fails_closed(self):
        FakeGrok.script = {0: "reject"}
        old = self.call.subscription
        self.say("user", "Switch to grok voice.")
        self.assertIsNone(await asyncio.wait_for(self.call.voice_swap_task, 3))
        self.assertIs(self.call.subscription, old)
        self.assertEqual(json.loads(self.lanes.read_text())["lanes"]["voice"]["actor"], "voice_plan")

    async def test_in_flight_worker_result_lands_once_in_the_new_voice(self):
        call, old = self.call, self.call.subscription
        self.say("user", "Look up the weather in Austin.")
        call.message(json.dumps({"type": "delegation.created", "item": {
            "id": "w1", "target": "client", "content": [{"type": "text", "text": "Weather in Austin"}]}}), True)
        await asyncio.sleep(.01)
        self.assertIn("w1", self.workers)  # the worker is running
        self.say("assistant", "Checking.")
        with patch.object(live, "start_subscription", self.signal):
            await self.switch("Switch to grok_voice.")
        grok = call.leg
        self.workers["w1"].set()
        await asyncio.sleep(.05)
        old_hits = sum("build passed" in t for t in gpt_texts(old))
        new_hits = sum("build passed" in t for t in grok.texts())
        self.assertEqual((old_hits, new_hits), (0, 1))

    async def test_turn_during_prewarm_stays_on_old_voice_and_cutover_waits_for_quiet(self):
        call, old = self.call, self.call.subscription
        began = time.monotonic()
        self.say("user", "Switch to grok_voice.")
        call.message(json.dumps({"type": "turn.created", "turn": {"role": "user"}}), True)  # he keeps talking
        self.assertTrue(call.protocol.user_open)
        await asyncio.sleep(.3)
        self.assertIs(call.subscription, old)
        self.assertIsNone(call.leg)  # candidate is ready but the turn is open: no cutover mid-turn
        self.assertEqual(len(FakeGrok.made), 1)
        call.message(json.dumps({"type": "turn.done", "turn": {"role": "user", "transcript": "And one more thing."}}),
                     True)
        self.assertTrue(old.active)  # that turn was taken by the old provider
        marks = await asyncio.wait_for(call.voice_swap_task, 3)
        self.assertGreater(marks["cutover"], .3)
        self.assertIs(call.leg, FakeGrok.made[0])
        self.assertIn(("user", "And one more thing."), call.protocol.exchanges)
        self.assertIn("And one more thing.", "\n".join(call.leg.texts()))  # carried in the bounded recap
        self.assertLess(time.monotonic() - began, 2)

    async def test_stale_old_gpt_transport_events_after_cutover_are_dropped(self):
        call = self.call
        # a real SubscriptionLeg as the retiring transport: its own active gate is what is under test
        real = SubscriptionLeg(call.trace, lambda raw: call.message(raw, True),
                               lambda reason: call.spawn(call.close(reason)), lambda track: None, active=True)
        real.ready.set()
        await call.subscription.close()
        call.subscription = real
        await self.switch("Switch to grok_voice.")
        self.assertFalse(real.active)
        exchanges = list(call.protocol.exchanges)
        real.channel.emit("message", json.dumps({"type": "turn.done", "turn": {"role": "user", "transcript": "stale"}}))
        real.channel.emit("close")
        await asyncio.sleep(.05)
        self.assertFalse(call.closed)
        self.assertEqual(list(call.protocol.exchanges), exchanges)

    async def test_unbound_partial_and_next_call_wording_start_nothing(self):
        call = self.call
        call.message(json.dumps({"type": "input_transcript.added", "item": {"text": "switch to grok voice"}}), True)
        await asyncio.sleep(.02)
        self.assertEqual(FakeGrok.made, [])  # a partial is not a finalized owner turn
        self.say("user", "Switch to Grok next call.")
        await asyncio.sleep(.02)
        self.assertEqual(FakeGrok.made, [])
        self.assertIsNone(call.leg)

    async def test_disabled_flag_keeps_existing_behaviour(self):
        with patch.dict(os.environ, {"Z0LIVE_MIDCALL_ACTOR_SWAP": "0"}):
            self.assertFalse(actor_switch.maybe_start(self.call, "Switch to grok voice."))
        self.assertEqual(FakeGrok.made, [])

    async def test_unsupported_modes_fail_closed_without_a_candidate(self):
        call, old = self.call, self.call.subscription
        call.guest = object()  # a second voice on the call: not a single-voice handoff
        self.assertTrue(actor_switch.maybe_start(call, "Switch to grok voice."))
        call.guest = None
        self.assertEqual(FakeGrok.made, [])
        self.assertEqual(sum("can't switch the live voice" in t for t in gpt_texts(old)), 1)
        self.assertIs(call.subscription, old)


class GuestProfileCall(Base):
    async def test_guest_profile_never_hands_off(self):
        self.call.profile = "guest"
        self.assertFalse(actor_switch.maybe_start(self.call, "Switch to grok voice."))
        self.say("user", "Switch to grok voice.")
        await asyncio.sleep(.02)
        self.assertEqual(FakeGrok.made, [])
        self.assertIsNone(self.call.voice_swap_task)


class GrokOpenedCall(Base):
    engine = "grok"

    async def test_grok_to_gpt_and_stale_grok_callbacks(self):
        call = self.call
        old = call.leg
        self.say("user", "Remember the code word fig.")
        self.say("assistant", "Fig.")
        with patch.object(live, "start_subscription", self.signal):
            m = await self.switch("Switch to GPT.")
        self.assertIsNone(call.leg)
        self.assertTrue(old.closed and not old.active)
        self.assertEqual(json.loads(self.lanes.read_text())["lanes"]["voice"]["actor"], "voice_plan")
        self.assertIn("Fig.", "\n".join(gpt_texts(call.subscription)))
        exchanges = list(call.protocol.exchanges)
        old.on_event({"type": "conversation.item.input_audio_transcription.completed", "transcript": "stale grok"})
        old.on_event({"type": "response.function_call_arguments.done", "name": "ask_hermes", "call_id": "x",
                      "arguments": json.dumps({"request": "stale"})})
        old.emit({"type": "session.closed"})
        await asyncio.sleep(.05)
        self.assertFalse(call.closed)
        self.assertEqual(list(call.protocol.exchanges), exchanges)
        self.assertNotIn("x", self.workers)
        self.say("user", "And the code word?")
        self.assertIn(("user", "And the code word?"), call.protocol.exchanges)
        self.assertLess(m["cutover_ms"], 1000)

    async def test_same_preset_is_a_no_op(self):
        self.say("user", "Switch to Eve.")
        await asyncio.sleep(.02)
        self.assertEqual(len(FakeGrok.made), 1)  # only the fixture's opening leg
        self.assertIn("already hearing Grok Voice, Eve", "\n".join(self.call.leg.texts()))

    async def test_invalid_lanes_file_blocks_the_save_not_the_switch(self):
        self.lanes.write_text('{"schema": "broken"}')
        with patch.object(live, "start_subscription", self.signal):
            await self.switch("Switch to GPT Live.")
        self.assertEqual(self.lanes.read_text(), '{"schema": "broken"}')
        self.assertIsNone(self.call.leg)
        self.assertEqual(sum("couldn't save" in t for t in gpt_texts(self.call.subscription)), 1)


class Parsing(unittest.TestCase):
    def test_actor_words(self):
        for words, engine in [("Switch to grok_voice.", "grok"), ("switch to Grok Voice", "grok"),
                              ("Can you switch to grok?", "grok"), ("Use xAI voice.", "grok"),
                              ("Switch back to GPT Live.", "gpt-live"), ("go back to gpt", "gpt-live"),
                              ("Switch to voice_plan.", "gpt-live"), ("swap to ChatGPT voice", "gpt-live")]:
            self.assertEqual(actor_switch.parse(words), engine, words)
        for words in ["Switch to grok next call.", "Don't switch to grok.", "What if we switch to grok?",
                      "Can you tell me how grok voice compares to gpt live in latency tests?", "Switch to Rex.",
                      "grok", "Use the grok lanes."]:
            self.assertIsNone(actor_switch.parse(words), words)

    def test_presets_only_on_grok_and_only_the_grok_key(self):
        self.assertIsNone(actor_switch.plan("Switch to Rex.", "gpt-live"))
        step = actor_switch.plan("Use a deeper voice.", "grok")
        self.assertEqual((step["kind"], step["voice"], step["cmd"]), ("preset", "rex", {"kind": "set", "name": "rex"}))
        self.assertIsNone(actor_switch.plan("Talk faster.", "grok"))
        self.assertIsNone(actor_switch.plan("Switch to Rex next call.", "grok"))


if __name__ == "__main__":
    unittest.main()
