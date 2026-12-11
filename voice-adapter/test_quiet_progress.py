"""A long Hermes job under the default quiet mode speaks no progress while it runs.

Owner N794 (11-27 15:38): "You keep giving me updates again, like every couple seconds". Quiet is the default
(quiet_mode.py); this pins what a long job may say on the real Call.receipt path: one honest cap line, never a
receipt, progress or unproven line, and nothing when the answer lands first. Time is scaled 100x.
"""
import asyncio
import unittest
from unittest.mock import patch

import mobile_live as live

SCALE = 0.01  # one trace second is 10 ms: STATUS_GAP 45 s -> 0.45 s


class QuietProgressTests(unittest.IsolatedAsyncioTestCase):
    async def lines_for(self, hold, *, quiet=True, requests=1):
        env = {"Z0LIVE_QUIET": "1" if quiet else "0"}
        with patch.dict("os.environ", env), \
                patch.object(live, "STATUS_GAP", 45 * SCALE), patch.object(live, "CAP_SECONDS", 90 * SCALE), \
                patch.object(live, "RECEIPT_SECONDS", 8 * SCALE), patch.object(live, "UNPROVEN_SECONDS", 30 * SCALE):
            call = live.Call(live.Manager(None), profile="")
            spoken = []
            call.speak_for = lambda did, text, **kw: spoken.append(text)
            call.floor_busy = lambda: False
            call.unproven = lambda did: True
            call.host_slots.state = call.chat_slots.state = lambda did: "running"
            runs = []
            for i in range(requests):
                call.hermes_path[f"d{i}"] = "background"
                job = asyncio.ensure_future(asyncio.sleep(hold * SCALE))
                runs.append(call.receipt(f"d{i}", job))
            await asyncio.gather(*runs)
            await call.close("test")
        return spoken

    async def test_a_five_minute_job_says_only_the_cap_line(self):
        lines = await self.lines_for(300)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("No answer on that after"), lines)

    async def test_five_long_jobs_share_one_cap_line(self):
        lines = await self.lines_for(300, requests=5)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("No answer on 5 requests after", lines[0])
        self.assertTrue(live.status_line(lines[0]))

    async def test_an_answer_before_the_cap_is_preceded_by_nothing(self):
        self.assertEqual(await self.lines_for(60), [])

    async def test_the_opt_out_still_speaks_progress(self):
        lines = await self.lines_for(300, quiet=False)
        self.assertIn(live.UNPROVEN, lines)  # the opt-out speaks the mark quiet drops, so the tests above can fail


if __name__ == "__main__":
    unittest.main()
