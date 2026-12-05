"""Recall on the call path (t_47576421): the records' cited block reaches the medium and slow lanes and the Hermes
turn, never the fast lane, and a missing, slow or broken lookup changes nothing."""
import asyncio
import os
import threading
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import call_recall
import mobile_live
import tiers

LIB = '''
def recall(question, before=None, k=6, refresh=False):
    if "boom" in question:
        raise RuntimeError("index gone")
    return {"hits": [{"locator": "pr:kvnloo/z0live#189", "ts": "2026-11-27", "title": "Live records"}]}


def render(res, max_chars=None):
    return "[header]\\n1. pr:kvnloo/z0live#189 (2026-11-27) Live records — status answers read the records"
'''


class LookupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="call-recall-"))
        (self.tmp / "recall.py").write_text(LIB)
        self.patches = [mock.patch.object(call_recall, "LIB", self.tmp / "recall.py"),
                        mock.patch.object(call_recall, "OFF", self.tmp / "seam-off"),
                        mock.patch.object(call_recall, "_mod", None)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_block_carries_the_cited_lines_under_the_call_header(self):
        out = call_recall.lookup("did the live records pull request land yet")
        self.assertEqual(out["hits"], ["pr:kvnloo/z0live#189"])
        self.assertTrue(out["text"].startswith(call_recall.HEAD))
        self.assertIn("1. pr:kvnloo/z0live#189 (2026-11-27)", out["text"])
        self.assertNotIn("[header]", out["text"])

    def test_recall_is_an_explicit_opt_in(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(call_recall.enabled())
            os.environ["Z0LIVE_CALL_RECALL"] = "1"
            self.assertTrue(call_recall.enabled())

    def test_short_requests_and_the_off_switch_look_nothing_up(self):
        self.assertEqual(call_recall.lookup("name")["err"], "short")
        (self.tmp / "seam-off").write_text("")
        out = call_recall.lookup("did the live records pull request land yet")
        self.assertEqual((out["text"], out["err"]), ("", "off"))

    def test_a_missing_library_or_a_broken_index_is_no_block(self):
        self.assertIn("index gone", call_recall.lookup("boom boom boom boom")["err"])
        with mock.patch.object(call_recall, "LIB", self.tmp / "absent.py"), mock.patch.object(call_recall, "_mod", None):
            self.assertEqual(call_recall.lookup("did the live records pull request land yet")["err"], "no library")


class CallPathTests(unittest.IsolatedAsyncioTestCase):
    def call(self, **over):
        call = mobile_live.Call.__new__(mobile_live.Call)
        call.manager = types.SimpleNamespace(http=None)
        call.protocol = types.SimpleNamespace(exchanges=[])
        call.context_text, call.closed, call.latest_did, call.profile = "", False, "d1", "example"
        call.counts, call.tasks, call.traces, call.call_recall = mobile_live.Counter(), set(), [], True
        call.trace = lambda event, **kw: call.traces.append((event, kw))
        call.say_first = lambda did, text: True
        call.ledger_brief = lambda did, *a, **kw: ""
        call.tier_claims_work = lambda did, text: False
        call.tier_speech, call.spoken_for, call.spoken = {}, {}, []
        call.speak_for = lambda did, text, **kw: call.spoken.append(text)
        call.claims_work = lambda text: False

        async def gate(did, text, source):
            return text
        call.gate_claims = gate
        for key, value in over.items():
            setattr(call, key, value)
        return call

    async def lanes(self, call, lookup, fast="The bracket draft is the newer one."):
        seen = {}

        async def race(http, tier, bindings, context, request, *, choices=None):
            seen[tier] = context
            return (fast, "f", 0.1, {}) if tier == "fast" and fast else ("", None, None, {"x": "SKIP"})
        cfg = {"fast": [{"model": "f"}], "medium": [{"model": "m"}], "slow": [{"model": "s"}]}
        with mock.patch.object(tiers, "race", race), mock.patch.object(tiers, "load", lambda: cfg), \
                mock.patch.object(tiers, "conductor_mode", return_value="normal"), \
                mock.patch.object(mobile_live.Call, "environment_text", return_value=""), \
                mock.patch.object(mobile_live, "live_picture", lambda: ""), \
                mock.patch.object(call_recall, "available", return_value=True), \
                mock.patch.object(call_recall, "lookup", lookup):
            await call.tier_lanes("d1", "did the live records pull request land yet")
        return seen

    async def test_medium_and_slow_lanes_get_the_block_and_the_fast_lane_does_not(self):
        call = self.call()
        seen = await self.lanes(call, lambda request: {"text": "BLOCK", "hits": ["pr:x#1"], "s": 0.01, "err": ""})
        self.assertNotIn("BLOCK", seen["fast"])
        self.assertIn("BLOCK", seen["medium"])
        self.assertIn("BLOCK", seen["slow"])
        self.assertEqual([kw["hits"] for event, kw in call.traces if event == "recall.block"], [["pr:x#1"]])

    async def test_slow_lookup_falls_back_within_the_lane_budget(self):
        release = threading.Event()
        def slow(request):
            release.wait(3)
            return {"text": "BLOCK", "hits": [], "s": 0.4, "err": ""}
        try:
            with mock.patch.object(call_recall, "LANE_WAIT", 0.05):
                seen = await asyncio.wait_for(self.lanes(self.call(), slow), 1)
        finally:
            release.set()
        self.assertEqual([("BLOCK" in seen[t]) for t in ("fast", "medium", "slow")], [False, False, False])

    async def test_recall_off_guest_or_shared_room_looks_nothing_up(self):
        for over in ({"call_recall": False}, {"profile": "guest"}, {"multi": object()}):
            def never(request):
                raise AssertionError("looked up")
            seen = await self.lanes(self.call(**over), never)
            self.assertEqual(set(seen), {"fast", "medium", "slow"})

    async def test_without_a_spoken_fast_answer_the_review_tiers_never_run(self):
        # Medium/slow only review a spoken fast answer; their own text is never said, so racing them is waste.
        def never(request):
            raise AssertionError("looked up for a review that cannot happen")
        call = self.call()
        seen = await self.lanes(call, lambda request: {"text": "BLOCK", "hits": [], "s": 0.01, "err": ""}, fast="")
        self.assertEqual(set(seen), {"fast"})
        self.assertEqual(call.spoken, [])
        skipped = [kw for event, kw in call.traces if event == "lanes.review_skipped"]
        self.assertEqual([kw["tiers"] for kw in skipped], [["medium", "slow"]])

    async def test_a_held_fast_answer_does_not_start_the_review_tiers(self):
        call = self.call(claims_work=lambda text: True)
        seen = await self.lanes(call, lambda request: {"text": "BLOCK", "hits": [], "s": 0.01, "err": ""},
                                fast="It's running now.")
        self.assertEqual(set(seen), {"fast"})
        self.assertEqual(call.spoken, [])
        self.assertIn("lanes.tier_claim_held", [event for event, _ in call.traces])

    async def test_a_spoken_fast_answer_is_reviewed_by_the_slower_tiers(self):
        call = self.call()
        seen = await self.lanes(call, lambda request: {"text": "", "hits": [], "s": 0.01, "err": ""})
        self.assertEqual(set(seen), {"fast", "medium", "slow"})
        self.assertEqual(call.spoken, ["The bracket draft is the newer one."])
        self.assertIn("The bracket draft is the newer one.", seen["medium"])  # the REVIEW block quotes it
        self.assertNotIn("lanes.review_skipped", [event for event, _ in call.traces])

    async def test_the_hermes_turn_gets_the_block_next_to_the_request(self):
        fetch = mock.AsyncMock(return_value="BLOCK")
        send = mock.AsyncMock(return_value="answer")
        call = self.call(host_context=lambda *a, **kw: "CALL CONTEXT", hermes_path={}, token="fixture",
                         delegation_credential=None, recall_text=fetch)
        with mock.patch.object(mobile_live.chat_continuity, "chat_memory", return_value=""), \
                mock.patch.object(mobile_live.chat_continuity, "ask_background", send):
            self.assertEqual(await call.ask_background("d1", "did it land", "sid"), "answer")
        fetch.assert_awaited_once_with("d1", "did it land", call_recall.HERMES_WAIT)
        text = send.await_args.args[4]
        self.assertTrue(text.endswith("CALL CONTEXT\n\nBLOCK\n\nRequest: did it land"))
        self.assertNotIn("BLOCK", call.side_request("did it land", did="d1"))


if __name__ == "__main__":
    unittest.main()
