"""The opt-in local voice engine: who gets admitted, what the call runs instead, and the server's Realtime dialect.
No models and no network: the cascade is a fake with the real interface."""
import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

import local_leg
import mobile_live

HERE = Path(__file__).resolve().parent
CALM = {"load_per_cpu": 0.3, "pressure": 1, "swap_free_mb": 2048.0}


class AdmissionTests(unittest.TestCase):
    def admit(self, facts=CALM, serving=True):
        with mock.patch.object(local_leg, "host", return_value=dict(facts)), \
                mock.patch.object(local_leg, "serving", return_value=serving):
            return mobile_live.admitted_engine("local")

    def test_a_calm_host_with_the_server_up_runs_the_local_engine(self):
        engine, record = self.admit()
        self.assertEqual(engine, "local")
        self.assertEqual((record["admitted"], record["reason"]), (True, "ok"))

    def test_any_strain_or_a_down_server_runs_gpt_live_and_says_why(self):
        for facts, serving, reason in [({**CALM, "load_per_cpu": 1.4}, True, "host_load"),
                                       ({**CALM, "pressure": 2}, True, "memory_pressure"),
                                       ({**CALM, "swap_free_mb": 100.0}, True, "swap"),
                                       (CALM, False, "server_down")]:
            with self.subTest(reason=reason):
                engine, record = self.admit(facts, serving)
                self.assertEqual(engine, "gpt-live")
                self.assertEqual((record["wanted"], record["admitted"], record["reason"]), ("local", False, reason))

    def test_gpt_live_and_grok_need_no_admission_and_unknown_names_fall_back(self):
        self.assertEqual(mobile_live.admitted_engine("gpt-live"), ("gpt-live", None))
        self.assertEqual(mobile_live.admitted_engine("grok"), ("grok", None))
        self.assertEqual(mobile_live.admitted_engine("chained")[0], "gpt-live")

    def test_the_on_device_actor_names_the_local_engine(self):
        self.assertEqual(mobile_live.ENGINES["on_device"], "local")

    def test_host_reads_swap_and_pressure_from_sysctl(self):
        out = {"kern.memorystatus_vm_pressure_level": "2",
               "vm.swapusage": "total = 8192.00M  used = 7371.19M  free = 820.81M  (encrypted)"}
        with mock.patch.object(local_leg, "_sysctl", side_effect=out.get):
            facts = local_leg.host()
        self.assertEqual((facts["pressure"], facts["swap_free_mb"]), (2, 820.81))


class CallFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_refused_local_call_is_a_gpt_live_call_from_its_first_event(self):
        rows = []
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HERMES_VOICE_ENGINE": "local"}), \
                mock.patch.object(mobile_live, "TRACE_DIR", Path(d)), \
                mock.patch.object(local_leg, "host", return_value={**CALM, "load_per_cpu": 1.5}):
            call = mobile_live.Call(mobile_live.Manager(None), "")
            try:
                rows = [json.loads(line) for line in Path(call.trace.path).read_text().splitlines()]
            finally:
                await call.mobile.close()
                await call.subscription.close()
        self.assertEqual(call.engine, "gpt-live")
        self.assertIsNone(call.leg)
        evs = {r["ev"]: r for r in rows}
        self.assertEqual(evs["engine.unavailable"]["reason"], "host_load")
        self.assertEqual(evs["call.created"]["engine"], "gpt-live")

    async def test_an_admitted_local_call_runs_the_local_leg(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HERMES_VOICE_ENGINE": "local"}), \
                mock.patch.object(mobile_live, "TRACE_DIR", Path(d)), \
                mock.patch.object(local_leg, "host", return_value=CALM), \
                mock.patch.object(local_leg, "serving", return_value=True):
            call = mobile_live.Call(mobile_live.Manager(None), "")
            try:
                self.assertEqual(call.engine, "local")
                self.assertIsInstance(call.leg, local_leg.LocalLeg)
                self.assertEqual(call.voice_facts(), ("local", local_leg.MODEL, "liquid"))
            finally:
                await call.mobile.close()
                await call.subscription.close()


class LegTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_hermes_answer_goes_back_as_a_tool_result_read_verbatim(self):
        call = SimpleNamespace(message=lambda *a: None, trace=lambda *a, **k: None, muted=False, closed=False)
        leg = local_leg.LocalLeg(call, "persona")
        sent = []

        async def raw(event, **_):
            sent.append(event)
        leg.raw = raw
        for text in ("Dentist at 3pm.", "Also gym at 6."):
            leg.outbound({"type": "delegation.context.append", "delegation_item_id": "c1", "channel": "speakable",
                          "content": [{"type": "input_text", "text": text}]})
            await asyncio.sleep(0.01)
        self.assertEqual([(e["type"], e.get("item", {}).get("output")) for e in sent],
                         [("conversation.item.create", "Dentist at 3pm."), ("response.create", None),
                          ("conversation.item.create", "Also gym at 6."), ("response.create", None)])
        self.assertEqual(leg.session(), {"instructions": "persona"})
        self.assertEqual(await leg.headers(), {})


class FakeWS:
    closed = False

    def __init__(self):
        self.events = []

    async def send_str(self, raw):
        self.events.append(json.loads(raw))


class FakeCascade:
    """local_cascade.Cascade's interface: ASR text, reply tokens, 48 kHz int16 TTS chunks."""
    def __init__(self, heard="what is seven times eight", reply="Seven times eight is fifty-six."):
        self.heard, self.said, self.systems = heard, reply, []

    async def asr(self, pcm16):
        return self.heard

    async def reply(self, history, user, system=""):
        self.systems.append(system)
        for word in self.said.split(" "):
            yield word + " "

    async def tts(self, text):
        yield np.full(960, 3000, np.int16)


def server_session(cascade):
    import local_voice_server as lvs
    args = lvs.parse([])
    return lvs.Session(FakeWS(), cascade, None, args)  # energy endpointer: commit after 1 s of quiet


def audio(ms, loud):
    pcm = np.full(24 * ms, 3000 if loud else 0, np.int16)
    return {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm.tobytes()).decode()}


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def talk(self, session, *events):
        for ev in events:
            await session.on_event(ev)
        if session.task:
            await session.task
        await asyncio.sleep(0.01)
        return [e["type"] for e in session.ws.events]

    async def test_a_turn_is_endpointed_transcribed_answered_and_spoken(self):
        s = server_session(FakeCascade())
        kinds = await self.talk(s, {"type": "session.update", "session": {"instructions": "You are Hermes."}},
                                audio(600, True), audio(1100, False))
        self.assertEqual(kinds, ["session.updated", "input_audio_buffer.speech_started",
                                 "input_audio_buffer.speech_stopped", "input_audio_buffer.committed",
                                 "conversation.item.input_audio_transcription.completed", "response.created",
                                 "response.output_audio_transcript.delta", "response.output_audio.delta",
                                 "response.output_audio_transcript.done", "response.done"])
        done = s.ws.events[-2]
        self.assertEqual(done["transcript"], "Seven times eight is fifty-six.")
        pcm = np.frombuffer(base64.b64decode(s.ws.events[-3]["delta"]), "<i2")
        self.assertEqual(len(pcm), 480)  # 48 kHz TTS chunk sent as 24 kHz
        self.assertTrue(s.engine.systems[0].startswith("You are Hermes."))

    async def test_skip_hands_the_callers_words_to_hermes_and_says_a_short_line(self):
        s = server_session(FakeCascade(heard="what's on my calendar", reply="SKIP"))
        await self.talk(s, audio(600, True), audio(1100, False))
        call = next(e for e in s.ws.events if e["type"] == "response.function_call_arguments.done")
        self.assertEqual((call["name"], json.loads(call["arguments"])), ("ask_hermes",
                                                                         {"request": "what's on my calendar"}))
        spoken = [e["transcript"] for e in s.ws.events if e["type"] == "response.output_audio_transcript.done"]
        self.assertEqual(spoken, ["Let me check."])

    async def test_a_hermes_answer_is_read_out_verbatim_on_response_create(self):
        s = server_session(FakeCascade())
        await self.talk(s, {"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": "call_local_1", "output": "Dentist at 3pm."}},
            {"type": "response.create"})
        await asyncio.gather(*s.speeches)
        spoken = [e["transcript"] for e in s.ws.events if e["type"] == "response.output_audio_transcript.done"]
        self.assertEqual(spoken, ["Dentist at 3pm."])

    async def test_speech_before_the_reply_is_heard_merges_the_fragment_into_the_next_turn(self):
        s = server_session(FakeCascade())
        gate = asyncio.Event()
        heard = []

        async def slow_asr(pcm16):
            heard.append(len(pcm16))
            if len(heard) == 1:
                await gate.wait()  # the first commit's reply is still in ASR when the caller goes on
            return "hey how's it going"
        s.engine.asr = slow_asr
        await s.on_event(audio(400, True))
        await s.on_event(audio(1100, False))
        first = s.task
        await asyncio.sleep(0)  # the reply is in ASR
        self.assertEqual(len(heard), 1)
        await s.on_event(audio(600, True))
        await asyncio.sleep(0)
        self.assertTrue(first.cancelled() or first.done())
        await s.on_event(audio(1100, False))
        await s.task
        self.assertEqual(len(heard), 2)
        self.assertGreater(heard[1], heard[0])  # the second utterance carries the fragment
        spoken = [e["transcript"] for e in s.ws.events if e["type"] == "response.output_audio_transcript.done"]
        self.assertEqual(len(spoken), 1)


class EngineCommandTests(unittest.TestCase):
    def test_engine_local_writes_the_on_device_actor_with_its_parts_and_back(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "lanes.json"  # absent: the command starts from the built-in default config
            env = {**os.environ, "Z0LIVE_LANES": str(cfg), "Z0INT_HOME": d}
            cli = [sys.executable, str(HERE.parent / "bin/z0live"), "engine"]
            out = json.loads(subprocess.run(cli + ["local"], env=env, capture_output=True, text=True,
                                            check=True).stdout)
            voice = json.loads(cfg.read_text())["lanes"]["voice"]
            self.assertEqual((out["engine"], voice["actor"]), ("local", "on_device"))
            self.assertEqual(voice["vad"], "smart-turn-v3.2")
            out = json.loads(subprocess.run(cli + ["gpt-live"], env=env, capture_output=True, text=True,
                                            check=True).stdout)
            self.assertEqual((out["engine"], json.loads(cfg.read_text())["lanes"]["voice"]["actor"]),
                             ("gpt-live", "voice_plan"))

    def test_engine_refuses_to_replace_a_config_it_cannot_validate(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "lanes.json"
            cfg.write_text('{"schema": "z0live.lanes.v1", "revision": "owner", "lanes": {}}')
            before = cfg.read_text()
            env = {**os.environ, "Z0LIVE_LANES": str(cfg), "Z0INT_HOME": d}
            out = subprocess.run([sys.executable, str(HERE.parent / "bin/z0live"), "engine", "local"], env=env,
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 1)
            self.assertIn("rejected", out.stderr)
            self.assertEqual(cfg.read_text(), before)


if __name__ == "__main__":
    unittest.main()
