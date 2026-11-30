"""Spoken TV navigation on a call: the owner's words press the TV directly; Hermes never runs for a bare command."""
import asyncio
import json
import unittest
from unittest.mock import patch

import mobile_live as live
import tv_link
from tv_intent import Screen

SCREEN = Screen(view="product", catalog=tv_link.CATALOG, pages={"stats": ("BAR CHART OF CALLS BY HOUR",)})


class TvNavCall(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.call = live.Call(live.Manager(None), profile="")
        self.sent, self.pressed = [], []
        self.call.send = lambda event, to_provider=False: self.sent.append(event)
        self.answer = {"ok": True, "seq": 7, "ms": 3.0}

        def press(act, timeout=0.8):
            self.pressed.append(act)
            return dict(self.answer)
        patches = [patch.object(tv_link, "press", press), patch.object(tv_link, "screen", lambda: SCREEN),
                   patch.object(live, "run_hermes", side_effect=AssertionError("Hermes must not run"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def asyncTearDown(self):
        await self.call.close("test")

    def provider(self, kind, **fields):
        self.call.message(json.dumps({"type": kind, **fields}), True)

    def words(self, *deltas):
        for d in deltas:
            self.provider("input_transcript.added", item={"type": "input_transcript", "text": d})

    def final(self, text, tid="t1"):
        self.provider("turn.done", turn={"id": tid, "role": "user", "transcript": text})

    def delegation(self, text, did="d1"):
        self.provider("delegation.created", item={"id": did, "type": "delegation", "target": "client",
                                                  "content": [{"type": "input_text", "text": text}]})

    def spoken(self):
        return " ".join(c.get("text", "") for e in self.sent for c in e.get("content", []) if isinstance(c, dict))

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0.01)

    def rows(self, kind):
        return [json.loads(line) for line in self.call.trace.path.read_text().splitlines()
                if json.loads(line).get("ev") == kind]

    async def test_streaming_words_press_the_tv_before_the_turn_ends(self):
        self.words(" Can you", " go to", " page one")
        await self.settle()
        self.assertEqual(self.pressed, ["view:home"])  # no turn.done yet: the press came from the live words

    async def test_kevins_page_one_never_reaches_hermes_and_presses_once(self):
        said = " Cool, um, let's test voice control over the TV dashboard. Um, can you go to page one"
        self.words(" Cool, um, let's test voice control over the TV dashboard.", " Um, can you go to page one")
        self.delegation(said.strip())
        self.final(said)
        await self.settle()
        self.assertEqual(self.pressed, ["view:home"])
        self.assertEqual(self.spoken().count("Home."), 1)

    async def test_final_only_commands_press_on_the_final_words(self):
        self.words(" go", " back")
        await self.settle()
        self.assertEqual(self.pressed, [])  # "go back" may still become "go back to what we said"
        self.final(" go back")
        await self.settle()
        self.assertEqual(self.pressed, ["last"])

    async def test_looks_like_uses_the_pages_words(self):
        self.final(" the one that looks like a bar chart")
        await self.settle()
        self.assertEqual(self.pressed, ["view:stats"])

    async def test_a_command_with_more_after_it_still_asks_the_agent(self):
        self.assertFalse(await self.call.tv_nav_answer("d1", "go to page one and tell me what is on it"))
        await self.settle()
        self.assertEqual(self.pressed, ["view:home"])

    async def test_other_words_never_touch_the_tv(self):
        self.assertFalse(self.call.tv_nav("d1", "what's the weather"))
        await self.settle()
        self.assertEqual(self.pressed, [])

    async def test_a_guest_call_never_drives_the_owners_tv(self):
        self.call.profile = "guest"
        self.assertFalse(await self.call.tv_nav_answer("d1", "go to page one"))
        self.assertEqual(self.pressed, [])

    async def test_a_tv_that_does_not_answer_falls_through_to_hermes_and_claims_nothing(self):
        self.answer = {"ok": False, "error": "URLError: refused", "ms": 1.0}
        self.assertFalse(await self.call.tv_nav_answer("d1", "go to page one"))
        self.assertEqual(self.pressed, ["view:home"])
        self.assertNotIn("Home.", self.spoken())  # 12:38 on 11-30: "switching the TV view now" before anything had

    async def test_the_receipt_waits_for_the_tvs_200(self):
        gate = __import__("threading").Event()
        real = tv_link.press

        def slow(act, timeout=0.8):
            gate.wait(5)
            return real(act, timeout)
        with patch.object(tv_link, "press", slow):
            job = asyncio.ensure_future(self.call.tv_nav_answer("d1", "go to page one"))
            await asyncio.sleep(0.1)
            self.assertNotIn("Home.", self.spoken(), "spoken before the TV answered")
            self.assertFalse(self.call.tv_nav("d1", "go to page one"), "a final turn never claims a press in flight")
            gate.set()
            self.assertTrue(await asyncio.wait_for(job, 5))
        self.assertEqual(self.spoken().count("Home."), 1)

    async def test_each_press_is_traced_with_its_latency(self):
        self.words(" go to page three")
        await self.settle()
        row = self.rows("tv.nav")[-1]
        self.assertEqual((row["act"], row["partial"], row["ok"]), ("view:factory", True, True))
        self.assertGreaterEqual(row["words_to_press_ms"], 0)
        self.assertLess(row["words_to_press_ms"], 1000)

    async def test_the_next_turn_may_press_the_same_page_again(self):
        self.words(" go to page one")
        self.final(" go to page one", tid="t1")
        await self.settle()
        self.words(" go to page one")
        await self.settle()
        self.assertEqual(self.pressed, ["view:home", "view:home"])


if __name__ == "__main__":
    unittest.main()
