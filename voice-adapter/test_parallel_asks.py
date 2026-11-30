"""Asks on one call run side by side (call_limits caps), end to end through mobile_live.Call."""
import asyncio
import unittest


class ParallelAsks(unittest.IsolatedAsyncioTestCase):
    """The 12:32 call: 4 runs at once queued asks #20-#24 ("queued as number two"). Eight at once now all run."""

    async def asyncSetUp(self):
        import json
        import mobile_live as live
        self.live, self.json = live, json
        self.call = live.Call(live.Manager(None), profile="clean")
        self.call.send = lambda event, to_provider=False, **kw: None
        self.call.chat = "20261128_161745_26a214"
        self.gate, self.running = asyncio.Event(), []

        async def chat_turn(did, request, sid):
            self.running.append(did)
            await self.gate.wait()
            return f"answer {did}"
        self.call.ask_chat_slot = chat_turn

    async def asyncTearDown(self):
        self.gate.set()
        await self.call.close("test")

    def queued(self):
        rows = map(self.json.loads, self.call.trace.path.read_text().splitlines())
        return [r["did"] for r in rows if r["ev"] == "delegation.queued"]

    async def test_eight_concurrent_asks_all_run_and_none_is_told_it_is_queued(self):
        jobs = [asyncio.ensure_future(self.call.ask_hermes(f"d{i}", f"ask {i}")) for i in range(8)]
        await asyncio.sleep(0.2)
        self.assertEqual(sorted(self.running), sorted(f"d{i}" for i in range(8)))
        self.assertEqual(self.queued(), [])
        self.gate.set()
        self.assertEqual(await asyncio.gather(*jobs), [f"answer d{i}" for i in range(8)])

    async def test_past_the_chat_turn_and_twelve_agents_the_next_ask_waits_and_is_told(self):
        jobs = [asyncio.ensure_future(self.call.ask_hermes(f"d{i}", f"ask {i}")) for i in range(14)]
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.running), 13)
        self.assertEqual(self.queued(), ["d13"])
        self.gate.set()
        await asyncio.gather(*jobs)


if __name__ == "__main__":
    unittest.main()
