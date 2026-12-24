"""Fast answers, correction and stale-turn protection without network calls."""
import asyncio
import os
import time
import unittest
from collections import Counter, deque
from unittest import mock

os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
import mobile_live as live  # noqa: E402
import tiers  # noqa: E402

FAST = [{"provider": "p", "model": "haiku"}, {"provider": "p", "model": "luna"}]


def fake_ask(answers, delays=None):
    async def ask(http, binding, system, user, timeout):
        await asyncio.sleep((delays or {}).get(binding["model"], 0))
        out = answers[binding["model"]]
        if isinstance(out, Exception):
            raise out
        return {"text": out, "first_s": 0.1, "total_s": 0.1}
    return ask


class RaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_action_ask_gets_a_spoken_ack_not_a_skip(self):
        ask = fake_ask({"haiku": "ACK: You want the TV switched; Hermes will report back.", "luna": "SKIP"})
        with mock.patch.object(tiers, "ask", ask):
            text, model, _, _ = await tiers.race(None, "fast", FAST, "", "Switch the TV to HDMI 2")
        self.assertEqual((text, model), ("ACK: You want the TV switched; Hermes will report back.", "haiku"))

    async def test_ack_that_claims_work_or_hands_the_step_back_is_dropped(self):
        for bad in ("ACK: Done, the TV is on HDMI 2.", "ACK: It started 3 jobs.", "ACK: You'll need to use the remote."):
            ask = fake_ask({"haiku": bad, "luna": "SKIP"})
            with mock.patch.object(tiers, "ask", ask):
                text, _, _, errors = await tiers.race(None, "fast", FAST, "", "Switch the TV")
            self.assertEqual(text, "", bad)
            self.assertIn("bad ack", errors.values(), bad)

    def test_prompt_forbids_cant_see_and_tell_him_to_do_it(self):
        self.assertIn("Never say you or Hermes can't see or control", tiers.SYSTEM)
        self.assertIn("never tell him to do the step himself", tiers.SYSTEM)

    async def test_skip_and_errors_lose_to_a_real_answer(self):
        ask = fake_ask({"haiku": "SKIP", "luna": "About 70 degrees."}, {"luna": 0.05})
        with mock.patch.object(tiers, "ask", ask):
            text, model, _, errors = await tiers.race(None, "fast", FAST, "", "q")
        self.assertEqual((text, model), ("About 70 degrees.", "luna"))
        self.assertEqual(errors, {"haiku": "SKIP"})

    async def test_skip_anywhere_is_a_skip_but_a_lowercase_skip_is_speech(self):
        ask = fake_ask({"haiku": "I can't send that message for you right now. SKIP", "luna": "You can skip breakfast."})
        with mock.patch.object(tiers, "ask", ask):
            text, model, _, _ = await tiers.race(None, "fast", FAST, "", "q")
        self.assertEqual((text, model), ("You can skip breakfast.", "luna"))

    async def test_no_answer_when_every_lane_skips_or_fails(self):
        ask = fake_ask({"haiku": "SKIP", "luna": RuntimeError("no Codex credentials")})
        with mock.patch.object(tiers, "ask", ask):
            text, model, _, errors = await tiers.race(None, "fast", FAST, "", "q")
        self.assertEqual((text, model), ("", None))
        self.assertEqual(set(errors), {"haiku", "luna"})

    async def test_device_handoff_and_oversized_answers_do_not_win(self):
        ask = fake_ask({"haiku": "You'll need to use the remote.", "luna": "x" * 221})
        with mock.patch.object(tiers, "ask", ask):
            text, _, _, _ = await tiers.race(None, "fast", FAST, "", "What does this setting do?")
        self.assertEqual(text, "")

    def test_every_lane_sees_the_brief_and_the_call_so_far(self):
        ctx = tiers.snapshot("The owner approved adb.", [("user", "hey"), ("assistant", "Hi there.")])
        self.assertIn("The owner approved adb.", ctx)
        self.assertIn("User: hey\nYou: Hi there.", ctx)


class Call:
    """Just what Call.tier_lanes touches."""
    tier_lanes = live.Call.tier_lanes
    say_first = live.Call.say_first
    ledger_brief = live.Call.ledger_brief
    ledger_item = live.Call.ledger_item
    tier_claims_work = live.Call.tier_claims_work
    ledger_call = live.Call.ledger_call
    claims_work = staticmethod(live.Call.claims_work)
    recall_start = live.Call.recall_start  # call_recall is unset here: no lookup (test_call_recall covers it)
    recall_text = live.Call.recall_text
    tier_heard = live.Call.tier_heard
    note_tier_speech = live.Call.note_tier_speech
    finish_tier_answer = live.Call.finish_tier_answer

    def __init__(self):
        self.id, self.item_of = "call-x", {}
        self.closed, self.context_text, self.counts, self.spoke, self.events = False, "", Counter(), [], []
        self.protocol = type("P", (), {"exchanges": deque()})()
        self.manager = type("M", (), {"http": None})()
        self.latest_did = "d1"
        self.tier_speech = {}
        self.input_loud_at = self.output_loud_at = float("-inf")
        self.audible = True

    async def gate_claims(self, did, text, source):
        return text

    def floor_busy(self):
        return False

    def speak_for(self, did, text, lane=False):
        self.spoke.append(text)
        if self.audible and len(self.spoke) == 1:
            self.output_loud_at = time.monotonic()
            self.note_tier_speech(text)

    def trace(self, ev, **kw):
        self.events.append(ev)


CFG = {"fast": [{"provider": "p", "model": "haiku"}], "medium": [{"provider": "p", "model": "sonnet"}],
       "slow": [{"provider": "p", "model": "opus"}]}


class SpeakTests(unittest.IsolatedAsyncioTestCase):
    async def run_lanes(self, call, answers, delays):
        with mock.patch.object(tiers, "ask", fake_ask(answers, delays)), mock.patch.object(tiers, "load", lambda: CFG):
            await call.tier_lanes("d1", "boiling point on Everest?")

    async def test_fast_answer_is_spoken_but_agreement_is_not(self):
        # Later tiers phrase the same answer differently; speaking them made the voice merge versions (11-20).
        call = Call()
        await self.run_lanes(call, {"haiku": "Water boils at about 70 C on Everest.",
                                    "sonnet": "On Everest water boils at about 70 C.",
                                    "opus": "About 70 C; pressure there is a third of sea level."},
                             {"haiku": 0, "sonnet": 0.02, "opus": 0.04})
        self.assertEqual(call.spoke, ["Water boils at about 70 C on Everest."])

    async def test_medium_corrects_once_after_audio_and_matching_transcript(self):
        call = Call()
        await self.run_lanes(call, {"haiku": "Water boils at 100 C on Everest.",
                                   "sonnet": "CORRECTION: Water boils at about 70 C on Everest.",
                                   "opus": "CORRECTION: The boiling point is about 70 C."},
                             {"opus": 0.02})
        self.assertEqual(call.spoke, ["Water boils at 100 C on Everest.",
                                      "Correction: Water boils at about 70 C on Everest."])
        self.assertIn("lanes.heard", call.events)

    async def test_superseded_and_unheard_fast_answer_gets_no_correction(self):
        call = Call()
        call.audible = False

        async def ask(http, binding, system, user, timeout):
            if binding["model"] == "haiku":
                return {"text": "Water boils at 100 C on Everest.", "first_s": 0.1}
            call.latest_did = "d2"
            return {"text": "CORRECTION: Water boils at about 70 C on Everest.", "first_s": 0.1}

        with mock.patch.object(tiers, "ask", ask), mock.patch.object(tiers, "load", lambda: CFG):
            await call.tier_lanes("d1", "boiling point on Everest?")
        self.assertEqual(call.spoke, ["Water boils at 100 C on Everest."])
        self.assertNotIn("lanes.heard", call.events)

    async def test_hermes_agreement_is_quiet_but_a_changed_count_corrects(self):
        call = Call()
        await self.run_lanes(call, {"haiku": "The answer is 14.", "sonnet": "SKIP", "opus": "SKIP"}, {})
        fast = call.tier_speech["d1"]
        self.assertEqual(await call.finish_tier_answer("d1", fast, "The answer is 14."), "")
        self.assertEqual(await call.finish_tier_answer("d1", fast, "The answer is 15."),
                         "Correction: The answer is 15.")

    async def test_quiet_once_hermes_answered(self):
        call = Call()
        call.hermes_done = {"d1"}
        await self.run_lanes(call, {"haiku": "a", "sonnet": "b", "opus": "c"}, {})
        self.assertEqual(call.spoke, [])

    async def test_quiet_once_a_newer_request_started(self):
        call = Call()
        call.latest_did = "d2"
        await self.run_lanes(call, {"haiku": "a", "sonnet": "b", "opus": "c"}, {})
        self.assertEqual(call.spoke, [])


if __name__ == "__main__":
    unittest.main()
