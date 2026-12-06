"""Live-call turbo (12-06): the owner's spoken, call-scoped turbo/ultra gate; the router lane's Groq settings; and the burst
swarm racing beside the fast lane instead of in front of it. Fake lanes, fake swarm, fake state; no network, made-up words."""
import asyncio
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
import lane_layout  # noqa: E402
import mobile_live as live  # noqa: E402
import tiers  # noqa: E402
from test_tiers import Call as StubCall  # noqa: E402

TEST_SR_URL = "http://router.example.invalid/v1"
CODEX = {"provider": "openai-codex", "model": "gpt-6-luna"}
CFG = {"fast": [CODEX]}
PRIVATE = "PRIVATE-BRIEF-MARKER"


class TurboWords(unittest.TestCase):
    def test_turbo_and_ultra(self):
        for text, mode in (("turbo", "turbo"), ("Turbo mode.", "turbo"), ("Hey, turn on turbo mode please", "turbo"),
                           ("let's go turbo", "turbo"), ("ultra", "ultra"), ("Ultra turbo!", "ultra"),
                           ("switch to ultra turbo mode", "ultra")):
            self.assertEqual(tiers.turbo_command(text), mode, text)

    def test_normal_clears(self):
        for text in ("normal mode", "Normal mode.", "turn off turbo", "exit turbo", "exit ultra mode", "stop turbo mode",
                     "back to normal mode", "please disable turbo"):
            self.assertEqual(tiers.turbo_command(text), "normal", text)

    def test_talk_about_turbo_is_not_a_command(self):
        for text in ("what is turbo mode", "my turbo charger is loud", "is turbo mode on?", "normal", "is that normal",
                     "turbo mode costs more, right?", "", None, "x " * 40 + "turbo"):
            self.assertIsNone(tiers.turbo_command(text), text)


class Real(unittest.IsolatedAsyncioTestCase):
    """The real Call: only the owner's spoken transcript reaches turbo_command."""

    async def asyncSetUp(self):
        self.calls = []

    async def asyncTearDown(self):
        for call in self.calls:
            await call.close("test")

    def make(self, profile=""):
        call = live.Call(live.Manager(None), profile=profile)
        self.calls.append(call)
        call.sent, call.events = [], []
        call.send = lambda event, to_provider=False, **_: call.sent.append(event)
        real = call.trace

        class Trace:
            def __getattr__(_, name):
                return getattr(real, name)

            def __call__(_, ev, **kw):
                call.events.append((ev, kw))

            def close(_):
                real.close()
        call.trace = Trace()
        return call

    def say(self, call, text, tid="u1"):
        call.message(json.dumps({"type": "turn.done", "turn": {"id": tid, "role": "user", "transcript": text}}), True)

    def spoken(self, call):
        return ["".join(c["text"] for c in e["content"]) for e in call.sent if e.get("channel") == "speakable"]

    async def test_owner_speech_sets_and_clears_the_call_mode(self):
        call = self.make()
        self.assertIsNone(call.turbo_mode)
        self.say(call, "Turbo mode.", "u1")
        self.assertEqual(call.turbo_mode, "turbo")
        self.assertIn("Turbo mode on for this call.", " ".join(self.spoken(call)))
        self.say(call, "ultra turbo", "u2")
        self.assertEqual(call.turbo_mode, "ultra")
        self.say(call, "normal mode", "u3")
        self.assertIsNone(call.turbo_mode)
        self.say(call, "turbo", "u4")
        self.say(call, "exit turbo", "u5")
        self.assertIsNone(call.turbo_mode)
        self.assertEqual(call.counts["turbo_turbo"] + call.counts["turbo_ultra"] + call.counts["turbo_normal"], 5)

    async def test_the_mode_command_is_not_also_a_hermes_run(self):
        call = self.make()
        with mock.patch.object(call, "ask_hermes", new_callable=mock.AsyncMock) as hermes:
            self.say(call, "turbo mode")
            call.message(json.dumps({"type": "delegation.created", "item": {
                "id": "d1", "target": "client", "content": [{"type": "text", "text": "turbo mode"}]}}), True)
            await asyncio.sleep(0.05)
        hermes.assert_not_called()

    async def test_a_guest_call_cannot_turn_it_on(self):
        call = self.make("guest")
        self.say(call, "turbo mode")
        self.say(call, "ultra", "u2")
        self.assertIsNone(call.turbo_mode)
        self.assertFalse(call.turbo_command("d1", "turbo mode"))  # even called directly

    async def test_typed_and_agent_relayed_text_cannot_turn_it_on(self):
        call = self.make()
        for kind in ("session.commentary.append", "session.thinking.append", "session.instructions.append"):
            call.message(json.dumps({"type": kind, "content": "turbo mode"}), False)  # the app / an agent, not the mic
        call.message(json.dumps({"type": "session.commentary.append", "content": "ultra", "delegation_id": "d9"}), False)
        self.assertIsNone(call.turbo_mode)
        # a delegation the provider relays (its paraphrase, not the owner's transcript) runs as an ordinary ask
        for patched in ("ask_hermes", "fable_lanes", "run_fable_lanes", "ttft_lane"):
            p = mock.patch.object(call, patched, new_callable=mock.AsyncMock)
            p.start()
            self.addCleanup(p.stop)
        call.protocol.seen.append("d2")
        call.message(json.dumps({"type": "delegation.created", "item": {
            "id": "d2", "target": "client", "content": [{"type": "text", "text": "ultra turbo"}]}}), True)
        await asyncio.sleep(0.05)
        self.assertIsNone(call.turbo_mode)

    async def test_a_muted_phone_cannot_set_it(self):
        call = self.make()
        call.muted = True
        self.say(call, "turbo mode")
        self.assertIsNone(call.turbo_mode)

    async def test_a_question_about_turbo_does_not_set_it(self):
        call = self.make()
        self.say(call, "what is turbo mode")
        self.assertIsNone(call.turbo_mode)

    async def test_ttl_lapses_and_close_clears(self):
        call = self.make()
        self.say(call, "turbo")
        with mock.patch.object(tiers, "conductor_mode", lambda: "normal"):
            self.assertEqual(call.effective_turbo_mode(tiers), "turbo")
            call.turbo_until = time.monotonic() - 1  # past its TTL
            self.assertEqual(call.effective_turbo_mode(tiers), "normal")
            self.assertIsNone(call.turbo_mode)
            self.say(call, "ultra", "u2")
            self.assertEqual(call.effective_turbo_mode(tiers), "ultra")
            await call.close("test")
            self.assertIsNone(call.turbo_mode)
            self.assertEqual(call.effective_turbo_mode(tiers), "normal")

    async def test_ttl_is_thirty_minutes_by_default(self):
        call = self.make()
        before = time.monotonic()
        self.say(call, "turbo")
        self.assertGreaterEqual(live.TURBO_TTL, 1800)
        self.assertAlmostEqual(call.turbo_until - before, live.TURBO_TTL, delta=2)

    async def test_without_a_call_mode_the_conductor_decides(self):
        call = self.make()
        with mock.patch.object(tiers, "conductor_mode", lambda: "ultra"):
            self.assertEqual(call.effective_turbo_mode(tiers), "ultra")


class OwnerStub(StubCall):
    """test_tiers' stub plus the pieces tier_lanes reads for an owner call (the real Call methods, bound by hand)."""
    effective_turbo_mode = live.Call.effective_turbo_mode
    swarm_lanes = live.Call.swarm_lanes
    profile = "owner"

    def __init__(self, profile="owner"):
        super().__init__()
        self.profile, self.findings, self.spoken_for, self.t0 = profile, {}, {}, time.monotonic()
        self.spoke_at, self.turbo_mode, self.turbo_until = [], None, 0.0

    def speak_for(self, did, text, lane=False):
        self.spoken_for.setdefault(did, []).append(text)
        self.spoke_at.append(round(time.monotonic() - self.t0, 2))
        super().speak_for(did, text, lane)


@mock.patch.object(lane_layout, "SR_URL", TEST_SR_URL)
class RouterStaysBare(unittest.IsolatedAsyncioTestCase):
    async def run_call(self, setup):
        call, seen = OwnerStub("owner"), {}
        call.context_text = PRIVATE
        call.protocol.exchanges.append(("user", PRIVATE + " earlier turn"))
        setup(call)

        async def ask(http, binding, system, user, timeout):
            seen[binding["model"]] = (system, user)
            return {"text": "Ottawa." if tiers.is_router(binding) else "SKIP", "first_s": 0.1}

        with mock.patch.object(tiers, "ask", ask), mock.patch.object(tiers, "load", lambda: CFG), \
                mock.patch.object(tiers, "conductor_mode", lambda: "normal"), \
                mock.patch.object(live.swarm, "up", mock.AsyncMock(return_value=False)):
            await call.tier_lanes("d1", "capital of Canada?")
        return call, seen

    async def test_call_turbo_races_the_router_with_the_bare_request_only(self):
        def turbo(call):
            call.turbo_mode, call.turbo_until = "turbo", time.monotonic() + 60
        call, seen = await self.run_call(turbo)
        router = tiers.SR_FAST["model"]
        self.assertEqual(seen[router], (tiers.SYSTEM.format(tier="fast"), "capital of Canada?"))
        self.assertNotIn(PRIVATE, " ".join(seen[router]))
        self.assertIn(PRIVATE, seen[CODEX["model"]][0])  # Hermes-login lanes still get the whole snapshot
        self.assertEqual(call.spoke, ["Ottawa."])
        self.assertIn("lanes.mode", call.events)

    async def test_ultra_does_too(self):
        def ultra(call):
            call.turbo_mode, call.turbo_until = "ultra", time.monotonic() + 60
        _, seen = await self.run_call(ultra)
        self.assertEqual(seen[tiers.SR_FAST["model"]][1], "capital of Canada?")
        self.assertNotIn(PRIVATE, " ".join(seen[tiers.SR_FAST["model"]]))

    async def test_no_call_mode_and_a_normal_conductor_never_asks_the_router(self):
        call, seen = await self.run_call(lambda call: None)
        self.assertNotIn(tiers.SR_FAST["model"], seen)
        self.assertEqual(call.spoke, [])

    async def test_a_lapsed_call_mode_never_asks_the_router(self):
        def lapsed(call):
            call.turbo_mode, call.turbo_until = "turbo", time.monotonic() - 1
        call, seen = await self.run_call(lapsed)
        self.assertNotIn(tiers.SR_FAST["model"], seen)


class Poster:
    """The adapter's aiohttp session, for one router call."""

    def __init__(self, text="Ottawa."):
        self.text, self.sent = text, []

    def post(self, url, json=None, timeout=None):
        poster = self

        class Reply:
            status = 200

            async def __aenter__(self):
                poster.sent.append((url, json))
                return self

            async def __aexit__(self, *exc):
                return False

            async def json(self, content_type=None):
                return {"choices": [{"message": {"content": poster.text}}]}
        return Reply()


@mock.patch.object(lane_layout, "SR_URL", TEST_SR_URL)
class RouterRequest(unittest.IsolatedAsyncioTestCase):
    async def test_reasoning_effort_low_room_for_the_answer_and_spoken_shape(self):
        http = Poster()
        out = await tiers.ask_router(http, {"provider": "custom", "model": "vllm-sr/b/groq-gpt-oss-20b",
                                            "base_url": TEST_SR_URL}, tiers.SYSTEM.format(tier="fast"), "capital?", 4)
        (url, body), = http.sent
        self.assertEqual(url, TEST_SR_URL + "/chat/completions")
        self.assertEqual((body["reasoning_effort"], body["max_tokens"], body["temperature"]), ("low", 450, 0))
        system = body["messages"][0]["content"]
        self.assertTrue(system.startswith(tiers.SYSTEM.format(tier="fast")))
        self.assertIn("At most 2 short sentences", system)
        self.assertIn("no markdown", system)
        self.assertNotIn("PRIVATE", json.dumps(body))
        self.assertEqual(body["messages"][1], {"role": "user", "content": "capital?"})
        self.assertEqual(out["text"], "Ottawa.")

    def test_the_shaped_answer_fits_what_race_will_speak(self):
        self.assertIn(str(tiers.MAX_SPOKEN), tiers.ROUTER_SHAPE)

    def test_the_default_router_model_pins_groq_20b(self):
        env = {k: v for k, v in os.environ.items() if k != "Z0LIVE_SR_FAST_MODEL"}
        code = "import tiers; print(tiers.SR_FAST['model'])"
        out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent, env=env, capture_output=True,
                             text=True, timeout=60).stdout.strip()
        self.assertEqual(out, "vllm-sr/b/groq-gpt-oss-20b")
        env["Z0LIVE_SR_FAST_MODEL"] = "vllm-sr/turbo"
        out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent, env=env, capture_output=True,
                             text=True, timeout=60).stdout.strip()
        self.assertEqual(out, "vllm-sr/turbo")


class GroqBody(unittest.TestCase):
    def test_a_gpt_oss_model_gets_low_effort_and_room_to_answer(self):
        body = live.groq_body("openai/gpt-oss-20b", "s", "u", 120)
        self.assertEqual((body["reasoning_effort"], body["max_tokens"]), ("low", 450))
        self.assertEqual(live.groq_body("openai/gpt-oss-20b", "s", "u", 600)["max_tokens"], 600)

    def test_the_default_qwen_model_is_sent_as_probed(self):
        body = live.groq_body("qwen/qwen3.8-27b", "s", "u", 120)
        self.assertEqual(body, {"model": "qwen/qwen3.8-27b", "max_tokens": 120,
                                "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]})


def claim(i, finding, verified=True):
    return {"ev": "claim", "i": i, "q": "q", "verified": verified, "finding": finding, "evidence": "e" * 8,
            "tools": ["Read"], "warm": True, "worker_s": 0.1, "s": 0.1}


class SwarmBesideFast(unittest.IsolatedAsyncioTestCase):
    """tier_lanes starts the swarm and the fast lane together; whichever speaks first owns the ask."""

    ASK = "boiling point on Everest?"
    FAST = "Water boils at about 70 C on Everest."

    async def run_call(self, script, fast_delay=0.0, profile="owner", setup=None, up=True):
        """script: async generator function(call) the fake swarm stream plays; returns (call, stream log)."""
        call, log = OwnerStub(profile), {"started": 0, "closed": 0}
        if setup:
            setup(call)

        async def stream(http, request, context="", deadline=None):
            log["started"] += 1
            try:
                async for ev in script(call):
                    yield ev
            finally:
                log["closed"] += 1

        async def ask(http, binding, system, user, timeout):
            await asyncio.sleep(fast_delay)
            return {"text": self.FAST if binding["model"] == "haiku" else "SKIP", "first_s": 0.1}

        with mock.patch.object(tiers, "ask", ask), mock.patch.object(tiers, "load", lambda: CFG_TIERS), \
                mock.patch.object(tiers, "conductor_mode", lambda: "normal"), \
                mock.patch.object(live.swarm, "up", mock.AsyncMock(return_value=up)), \
                mock.patch.object(live.swarm, "stream", stream):
            await call.tier_lanes("d1", self.ASK)
        return call, log

    async def test_a_slow_empty_swarm_does_not_hold_the_fast_answer(self):
        async def script(call):
            await asyncio.sleep(0.6)  # the lead call: slow, and it plans nothing
            yield {"ev": "plan", "claims": [], "lead_s": 0.6}

        call, log = await self.run_call(script)
        self.assertEqual(call.spoke, [self.FAST])
        self.assertLess(call.spoke_at[0], 0.3)  # spoken long before the swarm's plan arrived
        self.assertEqual((log["started"], log["closed"]), (1, 1))
        self.assertIn("swarm.plan", call.events)

    async def test_a_swarm_claim_first_means_the_fast_lane_says_nothing_more(self):
        async def script(call):
            yield {"ev": "plan", "claims": [{"q": "a"}], "lead_s": 0.0}
            yield claim(0, "The card is still todo.")
            yield {"ev": "done", "verified": 1, "s": 0.1}

        call, _ = await self.run_call(script, fast_delay=0.2)
        self.assertEqual(call.spoke, ["The card is still todo."])  # one telling, not two
        self.assertEqual(call.tier_speech["d1"].text, "The card is still todo.")
        self.assertNotIn("lanes.spoken", call.events)  # the fast lane's own telling was skipped

    async def test_a_verified_claim_after_the_fast_answer_adds_what_was_not_said(self):
        async def script(call):
            await asyncio.sleep(0.15)
            yield {"ev": "plan", "claims": [{"q": "a"}], "lead_s": 0.15}
            yield claim(0, "The Everest base camp thermometer reads minus four.")
            yield {"ev": "done", "verified": 1, "s": 0.2}

        call, _ = await self.run_call(script)
        self.assertEqual(call.spoke, [self.FAST, "The Everest base camp thermometer reads minus four."])
        self.assertTrue(call.tier_speech["d1"].text.startswith(self.FAST))

    async def test_a_claim_that_repeats_the_fast_answer_is_not_said_twice(self):
        async def script(call):
            await asyncio.sleep(0.15)
            yield {"ev": "plan", "claims": [{"q": "a"}], "lead_s": 0.15}
            yield claim(0, "Water boils at about 70 C on Everest.")
            yield {"ev": "done", "verified": 1, "s": 0.2}

        call, _ = await self.run_call(script)
        self.assertEqual(call.spoke, [self.FAST])
        self.assertIn("swarm.already_said", call.events)

    async def test_a_stale_ask_stops_reading_the_swarm_stream(self):
        async def script(call):
            yield {"ev": "plan", "claims": [{"q": "a"}], "lead_s": 0.0}
            await asyncio.sleep(0.1)
            call.__dict__.setdefault("hermes_done", set()).add("d1")  # Hermes answered meanwhile
            yield claim(0, "The card is still todo.")
            yield claim(1, "Another late claim.")

        call, log = await self.run_call(script)
        self.assertEqual(call.spoke, [self.FAST])
        self.assertIn("swarm.stale", call.events)
        self.assertEqual(log["closed"], 1)

    async def test_tier_lanes_cancelled_cancels_the_swarm_stream(self):
        async def script(call):
            yield {"ev": "plan", "claims": [{"q": "a"}], "lead_s": 0.0}
            await asyncio.sleep(30)
            yield {"ev": "done", "verified": 0, "s": 30}

        call, log = OwnerStub(), {"closed": 0}

        async def stream(http, request, context="", deadline=None):
            try:
                async for ev in script(call):
                    yield ev
            finally:
                log["closed"] += 1

        async def ask(http, binding, system, user, timeout):
            return {"text": "SKIP", "first_s": 0.1}

        with mock.patch.object(tiers, "ask", ask), mock.patch.object(tiers, "load", lambda: CFG_TIERS), \
                mock.patch.object(tiers, "conductor_mode", lambda: "normal"), \
                mock.patch.object(live.swarm, "up", mock.AsyncMock(return_value=True)), \
                mock.patch.object(live.swarm, "stream", stream):
            task = asyncio.create_task(call.tier_lanes("d1", self.ASK))
            await asyncio.sleep(0.2)
            self.assertFalse(task.done())  # waiting on the swarm
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.05)
        self.assertEqual(log["closed"], 1)

    async def test_a_closed_call_stops_the_swarm(self):
        async def script(call):
            yield {"ev": "plan", "claims": [{"q": "a"}], "lead_s": 0.0}
            await asyncio.sleep(0.1)
            call.closed = True
            yield claim(0, "The card is still todo.")

        call, log = await self.run_call(script)
        self.assertEqual(call.spoke, [self.FAST])  # spoken before the close; nothing after it
        self.assertEqual(log["closed"], 1)

    async def test_guest_and_swarm_down_never_start_the_swarm(self):
        async def script(call):
            raise AssertionError("the swarm must not run")
            yield

        call, log = await self.run_call(script, profile="guest")
        self.assertEqual((log["started"], call.spoke), (0, [self.FAST]))
        call, log = await self.run_call(script, up=False)
        self.assertEqual((log["started"], call.spoke), (0, [self.FAST]))

    async def test_a_swarm_failure_still_leaves_the_fast_answer(self):
        async def script(call):
            raise ConnectionRefusedError
            yield

        call, _ = await self.run_call(script)
        self.assertEqual(call.spoke, [self.FAST])
        self.assertIn("swarm.failed", call.events)


CFG_TIERS = {"fast": [{"provider": "p", "model": "haiku"}]}


if __name__ == "__main__":
    unittest.main()
