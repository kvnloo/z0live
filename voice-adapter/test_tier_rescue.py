"""R25: a withheld fast answer is never silence (200328 t=469), and an ask that points back at an earlier ask never
reaches the history-less fast lane (111420 t=1331)."""
import types
import unittest
from unittest import mock

import call_recall
import mobile_live
import prior_ask
import tiers

HANDOFF_13 = ("The November 19 Studio test was labeled warm, but our records don't say whether Hermes launch time "
              "was included.")
ASK_469 = "And was that for warm or cold? Does that account for launch time?"
ASK_1331 = "Thought I asked you to do that earlier today"
ASK_1379 = "I swear I asked you to change the worker cap and also restart. Can you check all the other sessions"


class PriorAskTests(unittest.TestCase):
    def test_earlier_asks_match(self):
        for text in (ASK_1331, ASK_1379, "I already asked you that", "Did I ask you to restart it?",
                     "I told you earlier to stop", "I think I told you about the worker cap", "Already told you.",
                     "I asked you this yesterday", "I thought I asked for the PR list",
                     "we already mentioned the cap"):
            self.assertTrue(prior_ask.is_prior_ask(text), text)

    def test_fresh_questions_do_not_match(self):
        for text in ("What's the weather today?", "What happened earlier in the Lakers game?", "Can I ask you something?",
                     "Is the build green?", "Ask me again tomorrow", "Who told you that story?", "I asked my brother to call",
                     "What time is it before the meeting?", "Did the PR land?", "Tell me what we said in the doc", "",
                     None):
            self.assertFalse(prior_ask.is_prior_ask(text), text)

    def test_repeat_cue_is_the_user_repeating_not_asking_whether(self):
        self.assertTrue(prior_ask.is_repeat_cue(ASK_1379))
        self.assertTrue(prior_ask.is_repeat_cue(ASK_1331))
        self.assertFalse(prior_ask.is_repeat_cue("Did I ask you to restart it?"))
        self.assertFalse(prior_ask.is_repeat_cue("Is the build green?"))


class RescueTests(unittest.IsolatedAsyncioTestCase):
    def call(self, **over):
        call = mobile_live.Call.__new__(mobile_live.Call)
        call.manager = types.SimpleNamespace(http=None)
        call.protocol = types.SimpleNamespace(exchanges=[])
        call.context_text, call.closed, call.latest_did, call.profile = "", False, "d1", "example"
        call.counts, call.tasks, call.traces, call.call_recall = mobile_live.Counter(), set(), [], True
        call.trace = lambda event, **kw: call.traces.append((event, kw))
        call.say_first = lambda did, text: True
        call.ledger_brief = lambda did, *a, **kw: ""
        call.tier_speech, call.spoken_for, call.spoken = {}, {}, []

        def speak(did, text, **kw):
            call.spoken.append(text)
            call.spoken_for.setdefault(did, []).append(text)
        call.speak_for = speak
        call.claims_work = lambda text: False

        async def gate(did, text, source):
            return text
        call.gate_claims = gate
        for key, value in over.items():
            setattr(call, key, value)
        return call

    async def run_lanes(self, call, request, answers):
        asked = []

        async def race(http, tier, bindings, context, request, *, choices=None):
            asked.append(tier)
            text = answers.get(tier, "")
            return (text, tier[0], 0.1, {}) if text else ("", None, None, {"x": "SKIP"})
        cfg = {"fast": [{"model": "f"}], "medium": [{"model": "m"}], "slow": [{"model": "s"}]}
        lookup = lambda request: {"text": "", "hits": [], "s": 0.01, "err": ""}  # noqa: E731
        with mock.patch.object(tiers, "race", race), mock.patch.object(tiers, "load", lambda: cfg), \
                mock.patch.object(tiers, "conductor_mode", return_value="normal"), \
                mock.patch.object(mobile_live.Call, "environment_text", return_value=""), \
                mock.patch.object(mobile_live, "live_picture", lambda: ""), \
                mock.patch.object(call_recall, "available", return_value=True), \
                mock.patch.object(call_recall, "lookup", lookup):
            await call.tier_lanes("d1", request)
        return asked

    def gate_drops_hedge(self):
        async def gate(did, text, source):
            return "" if source == "tier_fast" else text
        return gate

    async def test_replay_200328_t469_held_hedge_is_not_silence(self):
        call = self.call(gate_claims=self.gate_drops_hedge())
        with mock.patch.object(tiers, "RESCUE_WAIT", 0.2):
            await self.run_lanes(call, ASK_469, {"fast": HANDOFF_13})
        events = [event for event, _ in call.traces]
        self.assertIn("lanes.tier_claim_held", events)
        self.assertIn("lanes.rescue_fallback", events)
        self.assertNotIn("lanes.review_skipped", events)
        self.assertEqual(call.spoken, [tiers.NO_RECORD])

    async def test_a_proven_slower_line_speaks_instead_of_the_fallback(self):
        call = self.call(gate_claims=self.gate_drops_hedge())
        await self.run_lanes(call, ASK_469, {"fast": HANDOFF_13, "medium": "The records label it warm."})
        self.assertEqual(call.spoken, ["The records label it warm."])
        self.assertNotIn("lanes.rescue_fallback", [event for event, _ in call.traces])

    async def test_an_unproven_slower_line_never_speaks(self):
        async def gate(did, text, source):
            return "" if source in ("tier_fast", "tier_rescue") else text
        call = self.call(gate_claims=gate)
        with mock.patch.object(tiers, "RESCUE_WAIT", 0.2):
            await self.run_lanes(call, ASK_469, {"fast": HANDOFF_13, "medium": "It was warm, 3 seconds."})
        self.assertEqual(call.spoken, [tiers.NO_RECORD])

    async def test_no_fallback_over_something_already_said(self):
        call = self.call(gate_claims=self.gate_drops_hedge())
        call.spoken_for["d1"] = ["Hermes: it was cold."]
        with mock.patch.object(tiers, "RESCUE_WAIT", 0.2):
            await self.run_lanes(call, ASK_469, {"fast": HANDOFF_13})
        self.assertEqual(call.spoken, [])

    async def test_status_topic_hold_keeps_no_fallback(self):
        # A live-status or action-claim hold belongs to the status reader and Hermes: no honest-fallback line.
        call = self.call(claims_work=lambda text: True)
        await self.run_lanes(call, ASK_469, {"fast": "It's running now."})
        self.assertEqual(call.spoken, [])
        self.assertNotIn("lanes.rescue_fallback", [event for event, _ in call.traces])

    async def test_replay_111420_t1331_fast_lane_sits_out_and_medium_speaks_first(self):
        call = self.call()
        # The history role lane (read_lanes) fires on "asked"; isolate the fast/medium race this fix is about.
        with mock.patch.object(tiers, "roles_for", lambda request: []):
            asked = await self.run_lanes(call, ASK_1331, {"fast": "I don't see an earlier request in this conversation.",
                                                           "medium": "You did; routing already sends that to proton."})
        self.assertNotIn("fast", asked)
        self.assertEqual(call.spoken, ["You did; routing already sends that to proton."])
        self.assertIn("lanes.fast_deferred", [event for event, _ in call.traces])
        self.assertFalse([t for t in call.spoken if "don't see" in t])

    async def test_deferred_ask_with_no_slower_answer_adds_no_fallback_line(self):
        call = self.call()
        with mock.patch.object(tiers, "RESCUE_WAIT", 0.2):
            await self.run_lanes(call, ASK_1331, {})
        self.assertEqual(call.spoken, [])  # Hermes answers; no "nothing on record" claim about an earlier ask

    async def test_ordinary_question_still_races_fast_first_with_no_deferral(self):
        call = self.call()
        asked = await self.run_lanes(call, "Is a tomato a fruit?", {"fast": "Botanically, yes."})
        self.assertEqual(asked[0], "fast")
        self.assertEqual(call.spoken, ["Botanically, yes."])
        events = [event for event, _ in call.traces]
        self.assertNotIn("lanes.fast_deferred", events)
        self.assertNotIn("lanes.rescue_fallback", events)

    def test_fallback_line_carries_the_refusal_marker(self):
        import live_status
        self.assertIn(live_status.UNVERIFIED_ANSWER.rstrip("."), tiers.NO_RECORD)


if __name__ == "__main__":
    unittest.main()
