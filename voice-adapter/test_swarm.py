import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import swarm

os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
import mobile_live as live  # noqa: E402


class Fake:
    """A worker that answers with fixed text after `delay` s, as if its tool printed `output`."""

    def __init__(self, text, output, delay=0.0, auth_failed=False):
        self.text, self.output, self.delay, self.auth_failed, self.seat = text, output, delay, auth_failed, ""

    def fresh(self):
        return True

    def run(self, prompt, until):
        time.sleep(self.delay)
        return {**swarm.verdict(self.text, [self.output]), "tools": ["Read"], "text": self.text,
                "auth_failed": self.auth_failed}

    def close(self):
        pass


class Pool(swarm.Pool):
    """Fake workers on the default seat; `login` is what `claude auth status` says for it."""

    def __init__(self, workers, login=True):
        super().__init__(len(workers), spawn=None, seats=[""], auth=lambda seat: login)
        self.warm = list(workers)


class Health:
    """swarm's real HTTP handler on a free loopback port, serving `pool`."""

    def __init__(self, pool):
        self.saved, swarm.POOL = swarm.POOL, pool
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), swarm.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def get(self):
        try:
            with urllib.request.urlopen(self.url + "/health", timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read())

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        swarm.POOL = self.saved


class HealthTest(unittest.TestCase):
    """12-05: /health said {"ok": true, "warm": 6} while every worker answered "Failed to authenticate"."""

    def test_a_logged_out_seat_is_not_ok_even_with_live_worker_processes(self):
        health = Health(Pool([Fake("", ""), Fake("", "")], login=False))
        try:
            status, body = health.get()
        finally:
            health.close()
        self.assertEqual(status, 503)
        self.assertEqual((body["ok"], body["warm"]), (False, 0))
        self.assertEqual(body["seats"]["dead"], [{"seat": "default", "why": "logged out"}])

    def test_warm_workers_on_a_logged_in_seat_are_ok(self):
        health = Health(Pool([Fake("", ""), Fake("", "")]))
        try:
            self.assertEqual(health.get(), (200, {"ok": True, "warm": 2, "size": 2,
                                                  "seats": {"live": 1, "total": 1, "dead": []}}))
        finally:
            health.close()

    def test_a_claim_that_fails_to_authenticate_takes_its_seat_out_of_health(self):
        failed = "Failed to authenticate: OAuth session expired and could not be refreshed"
        pool = Pool([Fake(failed, "", auth_failed=True), Fake("", "")])
        events = list(swarm.burst(pool, "q", lead=lambda r, c: [{"q": "a", "where": "x"}], deadline=5))
        self.assertFalse(events[1]["verified"])
        self.assertEqual(pool.health()["ok"], False)
        self.assertEqual(pool.health()["seats"]["dead"],
                         [{"seat": "default", "why": "failed to authenticate on a claim"}])
        with self.assertRaises(RuntimeError):
            pool.take()  # no seat to spawn on: burst reports the claim unverified instead of using a dead login

    def test_the_adapter_falls_back_to_the_lanes_when_no_seat_is_logged_in(self):
        import asyncio

        import aiohttp

        async def up():
            async with aiohttp.ClientSession() as http:
                return await swarm.up(http)

        for login, want in ((False, False), (True, True)):
            health = Health(Pool([Fake("", "")], login=login))
            try:
                with mock.patch.object(swarm, "URL", health.url), mock.patch.object(swarm, "_UP", [0.0, False]):
                    self.assertIs(asyncio.run(up()), want)
            finally:
                health.close()


class WorkerAuthTest(unittest.TestCase):
    """The real Worker and logged_in() against a stand-in `claude` that prints what a logged-out seat printed 12-05."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        fake = Path(self.dir.name) / "claude"
        fake.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = auth ]; then echo \'{"loggedIn": false, "authMethod": "none"}\'; exit 0; fi\n'
            "read line\n"
            'echo \'{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"Failed to '
            'authenticate: OAuth session expired and could not be refreshed"}]},"error":"authentication_failed"}\'\n'
            'echo \'{"type":"result","subtype":"success","is_error":true,"result":"Failed to authenticate: OAuth '
            'session expired and could not be refreshed"}\'\n')
        fake.chmod(0o755)
        patcher = mock.patch.object(swarm, "CLAUDE", str(fake))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.dir.cleanup)

    def test_a_logged_out_seat_reads_as_logged_out(self):
        self.assertFalse(swarm.logged_in(""))

    def test_a_worker_on_an_expired_login_reports_auth_failed(self):
        worker = swarm.Worker("")
        out = worker.run("check one claim", time.monotonic() + 10)
        worker.proc.wait(5)
        self.assertTrue(out["auth_failed"])
        self.assertFalse(out["verified"])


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
