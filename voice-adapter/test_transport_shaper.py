import hashlib
import inspect
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent / "bench"))

import transport_bench  # noqa: E402
from transport_bench import CONDITIONS, FREEZE_AT_MS, FREEZE_MS, SHAPE_HEAD, shape_schedule  # noqa: E402


class ShaperScheduleTest(unittest.TestCase):
    def test_same_seed_same_schedule_every_arm(self):
        for cond in CONDITIONS:
            self.assertEqual(shape_schedule(cond, 4100, 3000), shape_schedule(cond, 4100, 3000))
        self.assertNotEqual(shape_schedule("jitter25", 4100, 3000), shape_schedule("jitter25", 4101, 3000))

    def test_clean_is_zero_delay_no_loss(self):
        self.assertEqual(set(shape_schedule("clean", 1, 2000)), {0.0})

    def test_head_unshaped_and_loss_rate(self):
        s = shape_schedule("loss1_jitter5", 4100, 50 * 900)
        self.assertEqual(s[:SHAPE_HEAD], [0.0] * SHAPE_HEAD)
        lost = sum(d is None for d in s) / (len(s) - SHAPE_HEAD)
        self.assertTrue(0.007 < lost < 0.013, lost)
        self.assertTrue(all(d is None or d >= 0 for d in s))

    def test_freeze_releases_as_one_burst(self):
        s = shape_schedule("freeze300_loss1", 4100, 1000)
        end = FREEZE_AT_MS + FREEZE_MS
        frozen = [i for i, d in enumerate(s) if d is not None and d > 0]
        self.assertTrue(frozen)
        self.assertTrue(all(20 * i + s[i] == end for i in frozen))
        self.assertEqual(frozen[0], FREEZE_AT_MS // 20)

    def test_reorder_delays_3pct_by_65ms_no_loss(self):
        s = shape_schedule("reorder", 4100, 50 * 900)
        self.assertEqual(s[:SHAPE_HEAD], [0.0] * SHAPE_HEAD)
        self.assertEqual(set(s), {0.0, 65.0})
        late = sum(d == 65.0 for d in s) / (len(s) - SHAPE_HEAD)
        self.assertTrue(0.025 < late < 0.035, late)
        self.assertEqual(s, shape_schedule("reorder", 4100, 50 * 900))
        self.assertNotEqual(s, shape_schedule("reorder", 4101, 50 * 900))

    def test_earlier_conditions_schedule_unchanged_by_v4(self):
        # sha256 prefixes of shape_schedule(c, 4100, 3000) at transport_bench/3 (ec752fb).
        want = {"clean": "86c5820fa5dfba08", "jitter5": "e7901afd44faf6fc", "jitter25": "0f3d05bcdb4aadbf",
                "loss1_jitter5": "d097845e658c8de6", "freeze300_loss1": "61b1bbfd93f5a5fc"}
        for c, h in want.items():
            got = hashlib.sha256(json.dumps(shape_schedule(c, 4100, 3000)).encode()).hexdigest()[:16]
            self.assertEqual(got, h, c)

    def test_earlier_conditions_schedule_unchanged_by_v5(self):
        # sha256 prefixes of shape_schedule(c, 4100, 3000) at transport_bench/4 (fba3c6c).
        want = {"clean": "86c5820fa5dfba08", "jitter5": "e7901afd44faf6fc", "jitter25": "0f3d05bcdb4aadbf",
                "loss1_jitter5": "d097845e658c8de6", "freeze300_loss1": "61b1bbfd93f5a5fc",
                "reorder": "7e2540a93534df94"}
        for c, h in want.items():
            got = hashlib.sha256(json.dumps(shape_schedule(c, 4100, 3000)).encode()).hexdigest()[:16]
            self.assertEqual(got, h, c)

    def test_far_late_conditions_are_r15_reconstructions(self):
        s = shape_schedule("far_late", 4100, 50 * 900)
        self.assertEqual({i: d for i, d in enumerate(s) if d},
                         {**{i: 2001.0 for i in (500, 501)}, **{i: 181.0 for i in range(502, 509)}})
        m = shape_schedule("far_late_mid", 4100, 50 * 900)
        self.assertEqual({i: d for i, d in enumerate(m) if d}, {i: 2001.0 for i in range(700, 705)})
        self.assertNotIn(None, s + m)  # no loss
        # 2001 ms late = arrives with packet index + 100, the aiortc backward-misorder reset distance.
        self.assertEqual(round(2001.0 / 20), 100)


class EndOfRunDiagnosticsTest(unittest.TestCase):
    """F4l-r2: config.jitter_buffer[] policy counters (gap_holds, delay_end_ms, delay_raises) must be sampled at the END
    of the scored window. transport_bench/11 sampled them after warmup, before the window, so gap_holds always read 0.
    The window-start values stay under *_window_start names."""

    def _buf(self, policy):
        return SimpleNamespace(_prefetch=0, capacity=128, guard=True, hybrid=True, slack_ms=90, delay_ms="adaptive",
                               gap_hold_ms=policy.gap_hold, policy=policy)

    def test_gap_holds_read_after_a_hold_fires(self):
        from test_audio_hybrid import drive, gap_hold, parked_with_later
        h = gap_hold(40)
        j = self._buf(h)
        start = transport_bench.jb_info([j])
        drive(h, parked_with_later([(560, 23)]), 600)  # one hold fires inside the "window"
        self.assertEqual(h.holds, 1)
        info = transport_bench.jb_info([j], start)[0]
        self.assertEqual(info["gap_holds"], 1)
        self.assertEqual(info["gap_holds_window_start"], 0)
        self.assertEqual(info["gap_hold_ms"], 40)

    def test_delay_fields_end_and_window_start(self):
        pol = SimpleNamespace(gap_hold=0, holds=0, delay=0, raises=0)
        j = self._buf(pol)
        start = transport_bench.jb_info([j])
        pol.delay, pol.raises = 60, 3
        info = transport_bench.jb_info([j], start)[0]
        self.assertEqual((info["delay_end_ms"], info["delay_raises"]), (60, 3))
        self.assertEqual((info["delay_window_start_ms"], info["delay_raises_window_start"]), (0, 0))

    def test_adapter_samples_after_the_scored_window(self):
        src = inspect.getsource(transport_bench.adapter)
        self.assertIn("jb_info(jbs, jb_start)", src)
        self.assertGreater(src.index("jb_info(jbs, jb_start)"), src.index("await asyncio.sleep(args.seconds)"))

    def test_version_13(self):
        self.assertEqual(transport_bench.VERSION, "transport_bench/13")


class FreezeGateBenchTest(unittest.TestCase):
    """F4m: transport_bench/13 = /12 + --hybrid-gap-hold-freeze MS; config.jitter_buffer[] reports gap_hold_freeze_ms."""

    def test_jb_info_reports_freeze_gate(self):
        pol = SimpleNamespace(gap_hold=40, gap_hold_freeze=200, holds=0, delay=0, raises=0)
        j = SimpleNamespace(_prefetch=0, capacity=128, guard=True, hybrid=True, slack_ms=90, delay_ms="adaptive",
                            gap_hold_ms=40, gap_hold_freeze_ms=200, policy=pol)
        self.assertEqual(transport_bench.jb_info([j])[0]["gap_hold_freeze_ms"], 200)

    def test_adapter_sets_freeze_env(self):
        src = inspect.getsource(transport_bench.adapter)
        self.assertIn("Z0LIVE_UPLINK_HYBRID_GAP_HOLD_FREEZE_MS", src)
        self.assertIn("args.hybrid_gap_hold_freeze", src)


if __name__ == "__main__":
    unittest.main()
