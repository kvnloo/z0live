import os
import time
import unittest
from unittest import mock

import swarm

os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
import mobile_live as live  # noqa: E402


class Fake:
    """A worker that answers with fixed text after `delay` s, as if its tool printed `output`."""

    def __init__(self, text, output, delay=0.0):
        self.text, self.output, self.delay = text, output, delay

    def fresh(self):
        return True

    def run(self, prompt, until):
        time.sleep(self.delay)
        return {**swarm.verdict(self.text, [self.output]), "tools": ["Read"], "text": self.text}

    def close(self):
        pass


class Pool(swarm.Pool):
    def __init__(self, workers):
        super().__init__(len(workers), spawn=None)
        self.warm = list(workers)


class VerdictTest(unittest.TestCase):
    def test_a_finding_is_verified_only_by_evidence_the_tool_printed(self):
        out = '{"active": 9168, "phase": "steady"}'
        ok = swarm.verdict('FINDING: The voice runs slot 9168.\nEVIDENCE: "active": 9168', [out])
        made_up = swarm.verdict("FINDING: The voice runs slot 9169.\nEVIDENCE: \"active\": 9169", [out])
        self.assertTrue(ok["verified"])
        self.assertEqual(ok["finding"], "The voice runs slot 9168.")
        self.assertFalse(made_up["verified"])

    def test_read_tool_line_numbers_and_spacing_do_not_hide_evidence(self):
        out = "     1\tstatus:    todo\n     2\tassignee:  tek"
        self.assertTrue(swarm.verdict("FINDING: It is still todo.\nEVIDENCE: status: todo", [out])["verified"])

    def test_unknown_and_short_evidence_never_verify(self):
        self.assertFalse(swarm.verdict("UNKNOWN: no access", ["anything"])["verified"])
        self.assertFalse(swarm.verdict("FINDING: Yes it is.\nEVIDENCE: on", ["it is on"])["verified"])


class BurstTest(unittest.TestCase):
    def test_the_lead_fans_one_claim_to_each_worker_and_the_fastest_comes_first(self):
        pool = Pool([Fake("FINDING: Slow one is done.\nEVIDENCE: slow fact here", "slow fact here", 0.3),
                     Fake("FINDING: Fast one is done.\nEVIDENCE: fast fact here", "fast fact here", 0.0)])
        lead = lambda request, context: [{"q": "a", "where": "x"}, {"q": "b", "where": "y"}]  # noqa: E731
        events = list(swarm.burst(pool, "two things?", lead=lead, deadline=5))
        self.assertEqual([e["ev"] for e in events], ["plan", "claim", "claim", "done"])
        self.assertEqual(events[1]["finding"], "Fast one is done.")
        self.assertEqual(events[-1]["verified"], 2)

    def test_a_lead_failure_still_checks_the_ask_itself(self):
        pool = Pool([Fake("FINDING: It is up.\nEVIDENCE: state = running", "state = running")])

        def lead(request, context):
            raise TimeoutError

        events = list(swarm.burst(pool, "is it up?", lead=lead, deadline=5))
        self.assertEqual(events[0]["claims"], [{"q": "is it up?", "where": "wherever the request points"}])
        self.assertEqual(events[0]["lead_error"], "TimeoutError")
        self.assertTrue(events[1]["verified"])

    def test_a_worker_that_overruns_the_deadline_does_not_hold_the_burst(self):
        pool = Pool([Fake("FINDING: Late.\nEVIDENCE: late fact here", "late fact here", 3.0)])
        began = time.monotonic()
        events = list(swarm.burst(pool, "q", lead=lambda r, c: [{"q": "a", "where": "x"}], deadline=0.2))
        self.assertLess(time.monotonic() - began, 2.5)
        self.assertEqual(events[-1], {**events[-1], "ev": "done", "verified": 0})


class Call:
    """Just what Call.swarm_lanes and finish_tier_answer touch."""
    swarm_lanes = live.Call.swarm_lanes
    finish_tier_answer = live.Call.finish_tier_answer
    tier_heard = live.Call.tier_heard

    def __init__(self):
        self.closed, self.latest_did, self.findings, self.tier_speech = False, "d1", {}, {}
        self.manager = type("M", (), {"http": None})()
        self.input_loud_at = float("-inf")
        self.spoke, self.events = [], []

    async def gate_claims(self, did, text, source):
        return text

    def floor_busy(self):
        return False

    def speak_for(self, did, text, lane=False):
        self.spoke.append(text)
        self.tier_speech[did].heard = True

    def trace(self, ev, **kw):
        self.events.append((ev, kw))


def claim(i, finding, verified):
    return {"ev": "claim", "i": i, "q": "q", "verified": verified, "finding": finding, "evidence": "e" * 8,
            "tools": ["Read"], "warm": True, "worker_s": 0.1, "s": 0.1}


def stream_of(events):
    async def stream(http, request, context=""):
        for ev in events:
            yield ev
    return stream


class SpeakTest(unittest.IsolatedAsyncioTestCase):
    async def speak(self, call, events):
        with mock.patch.object(live.swarm, "stream", stream_of(events)):
            return await call.swarm_lanes("d1", "which release and is the card done?", "", time.monotonic())

    async def test_only_verified_claims_are_spoken_and_the_first_is_timed(self):
        call = Call()
        spoke = await self.speak(call, [{"ev": "plan", "claims": [{"q": "a"}, {"q": "b"}], "lead_s": 1.0},
                                        claim(1, "The card is still todo.", True),
                                        claim(0, "The voice runs release seven.", False),
                                        {"ev": "done", "verified": 1, "s": 2.0}])
        self.assertTrue(spoke)
        self.assertEqual(call.spoke, ["The card is still todo."])
        self.assertEqual([kw["s"] >= 0 for ev, kw in call.events if ev == "swarm.first_verified"], [True])

    async def test_an_empty_plan_hands_the_ask_back_to_the_lanes(self):
        call = Call()
        self.assertFalse(await self.speak(call, [{"ev": "plan", "claims": [], "lead_s": 0.5}]))
        self.assertEqual(call.spoke, [])

    async def test_hermes_agreeing_with_the_swarm_says_nothing_more_and_a_change_corrects(self):
        call = Call()
        await self.speak(call, [{"ev": "plan", "claims": [{"q": "a"}], "lead_s": 1.0},
                                claim(0, "The answer is 14.", True), {"ev": "done", "verified": 1, "s": 2.0}])
        fast = call.tier_speech["d1"]
        self.assertEqual(await call.finish_tier_answer("d1", fast, "The answer is 14."), "")
        self.assertEqual(await call.finish_tier_answer("d1", fast, "The answer is 15."), "Correction: The answer is 15.")

    async def test_a_swarm_failure_falls_back_without_speaking(self):
        async def broken(http, request, context=""):
            raise ConnectionRefusedError
            yield

        call = Call()
        with mock.patch.object(live.swarm, "stream", broken):
            self.assertFalse(await call.swarm_lanes("d1", "q", "", time.monotonic()))
        self.assertIn("swarm.failed", [ev for ev, _ in call.events])


if __name__ == "__main__":
    unittest.main()
