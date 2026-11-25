"""Tier lanes: within a tier the first real answer wins; across tiers the first answer is spoken, a later one only
when it adds something, and nothing is spoken once Hermes answered or a newer request started. No network."""
import asyncio
import os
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

    def test_every_lane_sees_the_brief_and_the_call_so_far(self):
        ctx = tiers.snapshot("Kevin approved adb.", [("user", "hey"), ("assistant", "Hi Kevin.")])
        self.assertIn("Kevin approved adb.", ctx)
        self.assertIn("Kevin: hey\nYou: Hi Kevin.", ctx)


class Call:
    """Just what Call.tier_lanes touches."""
    tier_lanes = live.Call.tier_lanes
    say_first = live.Call.say_first
    tv_now = live.Call.tv_now
    recent_block = live.Call.recent_block

    def __init__(self):
        self.closed, self.context_text, self.counts, self.spoke, self.events = False, "", Counter(), [], []
        self.protocol = type("P", (), {"exchanges": deque()})()
        self.manager = type("M", (), {"http": None})()
        self.latest_did = "d1"

    def speak_for(self, did, text, lane=False):
        self.spoke.append(text)

    def trace(self, ev, **kw):
        self.events.append(ev)


CFG = {"fast": [{"provider": "p", "model": "haiku"}], "medium": [{"provider": "p", "model": "sonnet"}],
       "slow": [{"provider": "p", "model": "opus"}]}


class SpeakTests(unittest.IsolatedAsyncioTestCase):
    async def run_lanes(self, call, answers, delays):
        with mock.patch.object(tiers, "ask", fake_ask(answers, delays)), mock.patch.object(tiers, "load", lambda: CFG), \
                mock.patch.object(live.tv_context, "text", lambda *a: ""):
            await call.tier_lanes("d1", "boiling point on Everest?")

    async def test_only_the_first_tier_answer_is_spoken(self):
        # Later tiers phrase the same answer differently; speaking them made the voice merge versions (11-20).
        call = Call()
        await self.run_lanes(call, {"haiku": "Water boils at about 70 C on Everest.",
                                    "sonnet": "On Everest water boils at about 70 C.",
                                    "opus": "About 70 C; pressure there is a third of sea level."},
                             {"haiku": 0, "sonnet": 0.02, "opus": 0.04})
        self.assertEqual(call.spoke, ["Water boils at about 70 C on Everest."])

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


TV = ("On the TV now (Kevin's 85-inch TV, z0 lanes app): the factory view: every bot's chats on one event trace.\n"
      "Words on screen (largest first): 12 agents live across 4 bots")


class ContextTests(unittest.IsolatedAsyncioTestCase):
    """N160 (11-25): "slow and unaware ... no basic context on the conversation". Every lane, the fast one included,
    gets what the TV shows now and the call's last 10 turns."""

    def call_with_turns(self, n=14):
        call = Call()
        call.protocol.exchanges = live.Protocol().exchanges
        for i in range(n):
            call.protocol.exchanges.append(("user" if i % 2 == 0 else "assistant", f"turn {i}"))
        return call

    def test_the_call_keeps_its_last_10_turns(self):
        call = self.call_with_turns(14)
        self.assertEqual(live.CALL_TURNS, 10)
        self.assertEqual([t for _, t in call.protocol.exchanges], [f"turn {i}" for i in range(4, 14)])

    def test_snapshot_carries_the_tv_then_the_call(self):
        ctx = tiers.snapshot("brief", [("user", "what am I looking at")], TV)
        self.assertLess(ctx.index("On the TV now"), ctx.index("This call so far (last 1 turns"))
        self.assertIn("the factory view", ctx)
        self.assertNotIn("On the TV now", tiers.snapshot("brief", [], ""))
        self.assertIn("'On the TV now' block", tiers.SYSTEM)

    async def test_every_tier_gets_tv_state_and_last_10_turns(self):
        seen = []

        async def ask(http, binding, system, user, timeout):
            seen.append(system)
            return {"text": "SKIP", "first_s": 0.1, "total_s": 0.1}
        call = self.call_with_turns(14)
        with mock.patch.object(tiers, "ask", ask), mock.patch.object(tiers, "load", lambda: CFG), \
                mock.patch.object(live.tv_context, "text", lambda *a: TV):
            await call.tier_lanes("d1", "what does the grey band mean?")
        self.assertEqual(len(seen), 3)
        for system in seen:
            self.assertIn("12 agents live across 4 bots", system)
            self.assertIn("last 10 turns", system)
            self.assertIn("You: turn 13", system)
            self.assertNotIn("turn 3\n", system)
        self.assertIn("lanes.context", call.events)

    async def test_the_warm_fast_lane_ask_carries_tv_and_turns(self):
        asked = []

        class Haiku:
            async def ask(self, text, timeout=8):
                asked.append(text)
                return "The factory view: one bar per chat."
        call = self.call_with_turns(12)
        call.haiku = Haiku()
        call.ttft_lane = live.Call.ttft_lane.__get__(call)
        with mock.patch.object(live.tv_context, "text", lambda *a: TV):
            await call.ttft_lane("d1", "what am I looking at")
        self.assertTrue(asked[0].startswith("On the TV now"))
        self.assertIn("last 10 turns", asked[0])
        self.assertTrue(asked[0].endswith("Kevin just said: what am I looking at"))
        self.assertEqual(call.spoke, ["The factory view: one bar per chat."])

    async def test_a_dead_tv_server_costs_nothing(self):
        import tv_context
        tv_context._cache.update(t=0.0, base=None)
        self.assertEqual(tv_context.text("http://127.0.0.1:9", 0.3), "")
        call = self.call_with_turns(2)
        with mock.patch.object(live.tv_context, "text", lambda *a: ""):
            self.assertEqual(await call.tv_now("d1"), "")

    def test_screen_words_skip_clock_ticks(self):
        import tv_context
        dl = {"items": [{"k": "text", "s": "Wed 25 Nov · 13:22", "px": 20}, {"k": "text", "s": "14:00", "px": 15},
                        {"k": "text", "s": "6 agents live", "px": 58}, {"k": "rect"}]}
        self.assertEqual(tv_context.words(dl), "6 agents live")


if __name__ == "__main__":
    unittest.main()
