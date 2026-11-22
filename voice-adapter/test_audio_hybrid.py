"""R20 hybrid uplink pacer (Z0LIVE_UPLINK_DRAIN=hybrid): release ready frames on arrival, deadline timer only for a
missing head, PLC capped at 3 consecutive slots then park."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from aiortc import RTCRtpReceiver
from aiortc.rtp import RtpPacket

import mobile_live
from audio_hybrid import SHAPER_SLACK_MS, AudioHybridJitterBuffer, Hybrid, Slot


def arrive(h, i, t, payload=b"opus"):
    h.offer(i, payload, t)
    return h.poll(t)


class HybridTests(unittest.TestCase):
    """Ported from R20 (evidence/R20/test_hybrid.py); the sim-driven cases stay in the research evidence."""

    def test_arrival_first_and_no_clean_hold(self):
        h = Hybrid()
        for i in range(20):
            t = 900 + 20 * i
            self.assertEqual(arrive(h, i + 9000, t), Slot(i + 9000, t, False, b"opus"))
        due = h.deadline
        self.assertEqual(arrive(h, 9020, due), Slot(9020, due, False, b"opus"))

    def test_reorder_and_spaced_catchup(self):
        h = Hybrid()
        arrive(h, 0, 21)
        self.assertIsNone(arrive(h, 2, 60))
        self.assertEqual(arrive(h, 1, 65).index, 1)
        self.assertEqual(h.deadline, 70)
        self.assertIsNone(h.poll(69))
        self.assertEqual(h.poll(70).index, 2)

    def test_hole_commits_once_and_old_repair_is_ignored(self):
        h = Hybrid()
        arrive(h, 0, 21)
        self.assertIsNone(arrive(h, 2, 61))
        self.assertEqual(h.poll(91), Slot(1, 91, True))
        self.assertFalse(h.offer(1, b"late", 92))
        self.assertEqual(h.poll(96), Slot(2, 96, False, b"opus"))
        self.assertEqual(h.ignored, 1)

    def test_duplicate_does_not_overwrite_or_train(self):
        h = Hybrid()
        arrive(h, 0, 100)
        self.assertTrue(h.offer(2, b"first", 130))
        snapshot = list(h.offsets)
        self.assertFalse(h.offer(2, b"second", 145))
        self.assertEqual(list(h.offsets), snapshot)
        self.assertEqual(arrive(h, 1, 150).payload, b"opus")
        self.assertEqual(h.poll(155).payload, b"first")

    def test_budget_park_then_jump_after_long_freeze(self):
        h = Hybrid()
        arrive(h, 0, 21)
        for i in range(1, 4):
            due = h.deadline
            self.assertEqual(h.poll(due), Slot(i, due, True))
        self.assertIsNone(h.deadline)
        t = 1021
        for i in range(4, 47):  # a burst of stale data, not a coherent phase shift
            self.assertFalse(h.offer(i, b"stale", t))
        self.assertEqual(arrive(h, 50, t), Slot(50, t, False, b"opus"))
        self.assertEqual(h.skipped, 46)
        self.assertEqual(h.run, 0)

    def test_rebase_after_coherent_phase_step(self):
        h = Hybrid()
        arrive(h, 0, 21)
        for _ in range(3):
            h.poll(h.deadline)
        self.assertIsNone(arrive(h, 5, 191))
        self.assertIsNone(arrive(h, 6, 211))
        self.assertEqual(arrive(h, 7, 231), Slot(7, 231, False, b"opus"))
        self.assertEqual(list(h.offsets), [91])
        self.assertEqual(h.deadline, 301)

    def test_late_callback_never_backdates_or_bursts_plc(self):
        h = Hybrid()
        arrive(h, 0, 21)
        self.assertEqual(h.poll(500), Slot(1, 500, True))
        self.assertIsNone(h.poll(500))
        self.assertEqual(h.deadline, 520)
        with self.assertRaises(ValueError):
            h.poll(499)

    def test_forward_window_and_epoch_contract(self):
        h = Hybrid(window=4)
        arrive(h, 0, 21)
        self.assertFalse(h.offer(5, b"far-forward", 22))
        self.assertEqual(len(h.pending), 0)
        with self.assertRaises(ValueError):
            Hybrid(budget=0)


def packet(i, *, ssrc=111, pt=96, data=b"\x78opus"):
    p = RtpPacket(payload_type=pt, sequence_number=(65535 + i) & 0xFFFF,
                  timestamp=(0xFFFFFF00 + i * 960) & 0xFFFFFFFF, ssrc=ssrc)
    p._data = data
    return p


class HybridIndexTest(unittest.TestCase):
    def test_unwrap_and_epoch_filter(self):
        buf = AudioHybridJitterBuffer()
        self.assertEqual(buf.index(packet(0, data=b"")), None)
        self.assertEqual(buf.index(packet(0)), 0)
        buf._last = 0
        self.assertEqual(buf.index(packet(2)), 2)  # across the 16-bit sequence and 32-bit timestamp wrap
        self.assertEqual(buf.index(packet(-3)), -3)  # behind: Hybrid ignores it (index < next), no reset
        self.assertIsNone(buf.index(packet(1, ssrc=222)))
        self.assertIsNone(buf.index(packet(1, pt=97)))
        p = packet(1)
        p.timestamp += 1
        self.assertIsNone(buf.index(p))

    def test_shape(self):
        buf = AudioHybridJitterBuffer()
        self.assertEqual((buf.capacity, buf._prefetch, buf.guard, buf.hybrid, buf.paced), (16, 1, True, True, False))


class HybridBufferTest(unittest.IsolatedAsyncioTestCase):
    async def test_ready_frames_on_arrival_no_tick_hold(self):
        out = []
        buf = AudioHybridJitterBuffer(out.append)
        self.assertEqual(buf.add(packet(0)), (False, None))  # never hands a frame to the stock receiver path
        self.assertEqual(len(out), 1)  # released synchronously on arrival
        await asyncio.sleep(0.02)
        buf.add(packet(1))
        self.assertEqual(len(out), 2)
        self.assertEqual(out[1].timestamp, packet(1).timestamp)
        self.assertEqual(out[1].payload_type, 96)
        buf.close()

    async def test_hole_becomes_plc_on_timer_then_parks(self):
        out = []
        buf = AudioHybridJitterBuffer(out.append)
        buf.add(packet(0))
        await asyncio.sleep(0.4)  # silence: at most budget (3) PLC slots, then park (no unbounded filler)
        self.assertEqual([f.data for f in out], [b"\x78opus", b"\x78", b"\x78", b"\x78"])
        self.assertEqual(buf.concealed_ts, [packet(i).timestamp for i in (1, 2, 3)])
        self.assertIsNone(buf.handle)  # parked: no timer armed
        buf.add(packet(2))  # stale (already concealed): ignored
        buf.add(packet(20))  # fresh forward arrival after the outage: jump and release
        self.assertEqual(out[-1].timestamp, packet(20).timestamp)
        self.assertEqual(out[-1].data, b"\x78opus")
        self.assertGreaterEqual(buf.counts["ignored"], 1)
        buf.close()
        n = len(out)
        await asyncio.sleep(0.1)
        self.assertEqual(len(out), n)

    async def test_reorder_catchup_spacing(self):
        out, at = [], []
        loop = asyncio.get_running_loop()
        buf = AudioHybridJitterBuffer(lambda f: (out.append(f), at.append(loop.time())))
        buf.add(packet(0))
        buf.add(packet(2))  # head 1 missing: 2 waits
        self.assertEqual(len(out), 1)
        buf.add(packet(1))  # catch-up: 1 and 2 go out on the timer, each >= 5 ms after the previous dispatch
        await asyncio.sleep(0.04)
        self.assertEqual([f.timestamp for f in out], [packet(i).timestamp for i in range(3)])
        self.assertGreaterEqual(at[1] - at[0], 0.004)
        self.assertGreaterEqual(at[2] - at[1], 0.004)
        self.assertEqual(buf.counts["concealed"], 0)
        buf.close()


class ShaperSlackTest(unittest.TestCase):
    """F4h: the adapter's deadline slack is a fixed 90 ms (p99 arrival offset above the minimum of the seeded bench
    shaper, jitter25), not R20's adaptive 36-50 ms. Concealed late arrivals never train the estimator, so a 65 ms
    late packet must fit under the floor itself."""

    def test_adapter_slack_is_calibrated_floor(self):
        buf = AudioHybridJitterBuffer()
        self.assertEqual(SHAPER_SLACK_MS, 90)
        self.assertEqual((buf.policy.min_wait, buf.policy.grace, buf.slack_ms), (90, 90, 90))
        self.assertEqual(Hybrid().min_wait, 36)  # the R20 policy defaults are unchanged

    def test_65ms_late_head_waits_instead_of_plc(self):
        h = Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS)
        out = [arrive(h, i, 20 * i) for i in range(20)]
        late = []
        for t, i in sorted([(20 * 20 + 65, 20)] + [(20 * i, i) for i in range(21, 25)]):
            h.offer(i, b"opus", t)
            while h.deadline is not None and h.deadline <= t:
                late.append(h.poll(t))
        while h.next < 25:
            late.append(h.poll(h.deadline))
        slots = [s for s in out + late if s is not None]
        self.assertEqual([s.index for s in slots], list(range(25)))
        self.assertFalse(any(s.concealed for s in slots))

    def test_lost_head_still_concealed_at_slack(self):
        h = Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS)
        for i in range(20):
            arrive(h, i, 20 * i)
        h.offer(21, b"opus", 420)
        self.assertEqual(h.deadline, 20 * 20 + SHAPER_SLACK_MS)
        self.assertEqual(h.poll(h.deadline), Slot(20, 490, True))


def drive(h, events, until):
    """Feed (t, index) arrivals in time order, polling at every deadline; return slots released before `until`."""
    out, events = [], sorted(events)
    k = 0
    while True:
        dl = h.deadline
        if k < len(events) and (dl is None or events[k][0] <= dl):
            t = events[k][0]
            while k < len(events) and events[k][0] == t:
                h.offer(events[k][1], b"opus", t)
                k += 1
        elif dl is not None and dl <= until:
            t = dl
        else:
            return out
        while h.deadline is not None and h.deadline <= t:
            s = h.poll(t)
            if s is None:
                break
            out.append(s)


class StandingDelayTest(unittest.TestCase):
    """F4i (H_F8): a standing target delay D. A ready head is held until low phase + index * 20 + D; PLC only past
    that target plus the slack. D = 0 is the unchanged R20/F4h policy."""

    def test_default_is_zero_and_validated(self):
        self.assertEqual(Hybrid().delay, 0)
        with self.assertRaises(ValueError):
            Hybrid(delay=-1)

    def test_clean_frames_released_at_standing_target(self):
        h = Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS, delay=40)
        slots = drive(h, [(1000 + 20 * i, i) for i in range(10)], 1300)  # stop before the tail PLC for index 10
        self.assertEqual([(s.index, s.at, s.concealed) for s in slots], [(i, 1040 + 20 * i, False) for i in range(10)])

    def test_65ms_late_head_absorbed_without_plc_and_short_pause(self):
        h = Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS, delay=40)
        ev = [(20 * i, i) for i in range(25) if i != 20] + [(20 * 20 + 65, 20)]
        slots = drive(h, ev, 600)  # stop before the tail PLC for index 25 (due 25 * 20 + 40 + 90)
        self.assertEqual([s.index for s in slots], list(range(25)))
        self.assertFalse(any(s.concealed for s in slots))
        at = {s.index: s.at for s in slots}
        self.assertEqual(at[19], 19 * 20 + 40)
        self.assertEqual(at[20], 20 * 20 + 65)  # released on arrival, 25 ms past its target
        self.assertEqual(at[20] - at[19], 45)  # vs ~85 ms with D = 0 (F4h)
        h60 = Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS, delay=60)
        at60 = {s.index: s.at for s in drive(h60, ev, 600)}
        self.assertEqual(at60[20] - at60[19], 25)

    def test_lost_head_concealed_at_target_plus_slack(self):
        h = Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS, delay=60)
        slots = drive(h, [(20 * i, i) for i in range(20)] + [(420, 21)], 500)
        self.assertEqual(slots[-1], Slot(19, 19 * 20 + 60, False, b"opus"))
        self.assertEqual(h.deadline, 20 * 20 + 60 + SHAPER_SLACK_MS)
        self.assertEqual(h.poll(h.deadline), Slot(20, 550, True))
        self.assertEqual(h.poll(555), Slot(21, 555, False, b"opus"))  # past its target: catch-up spacing

    def test_adapter_reads_env_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("Z0LIVE_UPLINK_HYBRID_DELAY_MS", None)
            buf = AudioHybridJitterBuffer()
            self.assertEqual((buf.policy.delay, buf.delay_ms), (0, 0))
        for raw, want in (("40", 40), ("60", 60), ("junk", 0), ("-5", 0)):
            with mock.patch.dict(os.environ, {"Z0LIVE_UPLINK_HYBRID_DELAY_MS": raw}):
                buf = AudioHybridJitterBuffer()
                self.assertEqual((buf.policy.delay, buf.delay_ms), (want, want), raw)
                self.assertEqual(buf.slack_ms, SHAPER_SLACK_MS)


def reorder_events(late_at, late_ms=65, n=200):
    """Clean 20 ms arrivals 0..n-1, except the indices in `late_at`, which arrive `late_ms` late."""
    return [(20 * i + (late_ms if i in late_at else 0), i) for i in range(n)]


def adaptive():
    return Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS, adaptive=True)


class AdaptiveDelayTest(unittest.TestCase):
    """F4j: adaptive standing delay. D = 0 while clean; a reorder or a late head (> one period past its target)
    raises D at once to a rolling-quantile lateness target + margin, clamped to 40-60 ms; after a quiet hold D
    decays 1 ms per released real frame (never a pause). PLC slack (90 ms) and park/jump are unchanged."""

    def test_default_off_and_validated(self):
        h = Hybrid()
        self.assertFalse(h.adaptive)
        self.assertEqual(h.delay, 0)
        with self.assertRaises(ValueError):
            Hybrid(adaptive=True, adapt_min=60, adapt_max=40)

    def test_clean_stream_keeps_zero_delay(self):
        h = adaptive()
        slots = drive(h, [(20 * i, i) for i in range(100)], 2000)
        self.assertEqual([(s.index, s.at, s.concealed) for s in slots], [(i, 20 * i, False) for i in range(100)])
        self.assertEqual((h.delay, h.raises), (0, 0))

    def test_small_jitter_does_not_raise(self):
        h = adaptive()
        drive(h, [(20 * i + (i * 7) % 15, i) for i in range(100)], 2000)  # <= 14 ms late, in order
        self.assertEqual((h.delay, h.raises), (0, 0))

    def test_reorder_raises_to_clamped_target_and_absorbs_the_next(self):
        h = adaptive()
        slots = drive(h, reorder_events({20, 40}, n=60), 1100)
        self.assertFalse(any(s.concealed for s in slots))
        at = {s.index: s.at for s in slots}
        self.assertEqual(at[20] - at[19], 85)  # first event: D was 0, same pause as F4h
        self.assertEqual(h.delay, 60)  # 65 ms late + 5 margin, clamped to 60
        self.assertEqual(at[21], 21 * 20 + 60)  # raise costs no extra pause: the stream was already behind
        self.assertEqual(at[40] - at[39], 25)  # second event absorbed (F4i H60 behaviour)
        self.assertEqual(h.raises, 2)

    def test_target_floor_is_40(self):
        h = adaptive()
        drive(h, reorder_events({20}, late_ms=25, n=40), 600)  # 25 ms late, out of order -> 30, clamped up to 40
        self.assertEqual(h.delay, 40)

    def test_decay_back_to_zero_without_a_pause(self):
        h = adaptive()
        slots = drive(h, reorder_events({20}, n=400), 8000)
        self.assertEqual(h.delay, 0)
        real = [s.at for s in slots if not s.concealed and s.index > 20]
        self.assertLessEqual(max(b - a for a, b in zip(real, real[1:])), 20)  # shrinking never opens a gap
        at = {s.index: s.at for s in slots}
        self.assertEqual(at[150], 150 * 20 + 60)  # held for the quiet hold (3 s) before decaying
        self.assertEqual(at[399], 399 * 20)

    def test_lost_head_does_not_raise(self):
        h = adaptive()
        slots = drive(h, [(20 * i, i) for i in range(40) if i != 20], 900)
        self.assertEqual(Slot(20, 20 * 20 + SHAPER_SLACK_MS, True), [s for s in slots if s.index == 20][0])
        self.assertEqual((h.delay, h.raises), (0, 0))

    def test_adapter_env_adaptive(self):
        with mock.patch.dict(os.environ, {"Z0LIVE_UPLINK_HYBRID_DELAY_MS": "adaptive"}):
            buf = AudioHybridJitterBuffer()
            self.assertTrue(buf.policy.adaptive)
            self.assertEqual((buf.policy.delay, buf.delay_ms, buf.slack_ms), (0, "adaptive", SHAPER_SLACK_MS))
        with mock.patch.dict(os.environ, {"Z0LIVE_UPLINK_HYBRID_DELAY_MS": "40"}):
            buf = AudioHybridJitterBuffer()
            self.assertFalse(buf.policy.adaptive)
            self.assertEqual(buf.delay_ms, 40)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("Z0LIVE_UPLINK_HYBRID_DELAY_MS", None)
            self.assertFalse(AudioHybridJitterBuffer().policy.adaptive)


def gap_hold(w, **kw):
    return Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS, gap_hold=w, **kw)


def parked_with_later(extra):
    """0..19 on time, 20-22 never (PLC at 490/510/530 -> parked, next 23), 25 on time at 500, plus `extra`."""
    return [(20 * i, i) for i in range(20)] + [(500, 25)] + extra


def far_late_events(n=520):
    """The bench far_late schedule at unit scale (ideal loopback): 500-501 +2001 ms, 502-508 +181 ms."""
    late = {i: 2001 if i <= 501 else 181 for i in range(500, 509)}
    return [(20 * i + late.get(i, 0), i) for i in range(n)]


class GapHoldTest(unittest.TestCase):
    """F4l (R33): one-shot gap hold at park exit. Started only when parked AND the next uncommitted index is absent
    AND a later packet is buffered; releases the expected index as soon as it arrives (even past the grace); at
    expiry resumes at the oldest buffered frame; later arrivals never refresh it. Default 0 = off (F4j unchanged)."""

    def test_default_off_and_validated(self):
        self.assertEqual(Hybrid().gap_hold, 0)
        with self.assertRaises(ValueError):
            Hybrid(gap_hold=-1)
        h = Hybrid(min_wait=SHAPER_SLACK_MS, grace=SHAPER_SLACK_MS)
        slots = drive(h, parked_with_later([(560, 23)]), 600)
        self.assertEqual([(s.index, s.at, s.concealed) for s in slots][-4:],
                         [(20, 490, True), (21, 510, True), (22, 530, True), (25, 535, False)])  # F4j: jump

    def test_expected_index_within_hold_is_emitted_not_skipped(self):
        h = gap_hold(40)
        slots = drive(h, parked_with_later([(560, 23)]), 600)  # 23 is 100 ms late: past the 90 ms grace
        got = [(s.index, s.at, s.concealed) for s in slots][-5:]
        self.assertEqual(got, [(20, 490, True), (21, 510, True), (22, 530, True), (23, 560, False),
                               (25, 570, False)])  # 24 never came: resume at the oldest buffered at expiry (530 + 40)
        self.assertEqual((h.skipped, h.holds), (1, 1))

    def test_nothing_arrives_resume_at_oldest_after_w(self):
        h = gap_hold(40)
        slots = drive(h, parked_with_later([]), 600)
        self.assertEqual(slots[-1], Slot(25, 570, False, b"opus"))
        self.assertEqual(h.skipped, 2)

    def test_later_arrivals_do_not_refresh_the_hold(self):
        h = gap_hold(40)
        slots = drive(h, parked_with_later([(520, 26), (540, 27), (560, 28)]), 600)
        at = {s.index: s.at for s in slots}
        self.assertEqual((at[25], at[26], at[27], at[28]), (570, 575, 580, 585))
        self.assertEqual(h.holds, 1)

    def test_hold_starts_at_later_arrival_when_parked_empty(self):
        h = gap_hold(40)
        ev = [(20 * i, i) for i in range(20)] + [(600, 30)]  # parked at 530 with nothing buffered
        slots = drive(h, ev, 700)
        self.assertEqual(slots[-1], Slot(30, 640, False, b"opus"))

    def test_far_late_w80_catches_503_w40_does_not(self):
        for w, want in ((0, set()), (40, set()), (80, {503})):
            h = gap_hold(w, adaptive=True)
            real = {s.index for s in drive(h, far_late_events(), 10600) if not s.concealed}
            self.assertEqual(real & set(range(500, 509)), want, w)
            self.assertIn(509, real)

    def test_adapter_reads_env_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("Z0LIVE_UPLINK_HYBRID_GAP_HOLD_MS", None)
            buf = AudioHybridJitterBuffer()
            self.assertEqual((buf.policy.gap_hold, buf.gap_hold_ms), (0, 0))
        for raw, want in (("40", 40), ("80", 80), ("junk", 0), ("-5", 0)):
            with mock.patch.dict(os.environ, {"Z0LIVE_UPLINK_HYBRID_GAP_HOLD_MS": raw}):
                buf = AudioHybridJitterBuffer()
                self.assertEqual((buf.policy.gap_hold, buf.gap_hold_ms), (want, want), raw)


def gated(w=40, freeze=200, **kw):
    return gap_hold(w, gap_hold_freeze=freeze, **kw)


def view(slots):
    return [(s.index, s.at, s.concealed) for s in slots]


def freeze_then(t, index=30):
    """0..19 on time (last arrival at 380), then silence until one on-time `index` arrives at t (parked at 530)."""
    return [(20 * i, i) for i in range(20)] + [(t, index)]


class FreezeGatedHoldTest(unittest.TestCase):
    """F4m: the F4l gap hold fires ONLY when the park follows a freeze-like silence (no packet arrived for >= the gate,
    200 ms). Otherwise the pacer is exactly F4j (hold 0). Gate 0 = ungated F4l hold (default)."""

    def test_default_ungated_and_validated(self):
        self.assertEqual(Hybrid().gap_hold_freeze, 0)
        with self.assertRaises(ValueError):
            Hybrid(gap_hold_freeze=-1)
        h = gap_hold(40)  # ungated F4l: still fires after a 120 ms silence
        drive(h, parked_with_later([(560, 23)]), 600)
        self.assertEqual(h.holds, 1)

    def test_short_gap_does_not_fire(self):
        # parked_with_later: last arrival 19 at 380, 25 at 500 -> 120 ms silence < 200: behave exactly like F4j.
        for extra in ([], [(560, 23)], [(520, 26), (540, 27), (560, 28)]):
            a, m = gap_hold(0), gated()
            self.assertEqual(view(drive(m, parked_with_later(extra), 700)),
                             view(drive(a, parked_with_later(extra), 700)), extra)
            self.assertEqual((m.holds, m.skipped), (0, a.skipped), extra)

    def test_fires_after_freeze_silence(self):
        for t in (580, 600):  # 200 and 220 ms with no arrival
            h = gated()
            at = {s.index: (s.at, s.concealed) for s in drive(h, freeze_then(t), 800)}
            self.assertEqual(h.holds, 1, t)
            self.assertEqual(at[30], (t + 40, False), t)  # held W=40, then resume at the oldest
            a = gap_hold(0)
            self.assertEqual({s.index: s.at for s in drive(a, freeze_then(t), 800)}[30], t)  # F4j: jump at once

    def test_silence_just_under_gate_is_f4j(self):
        a, m = gap_hold(0), gated()
        self.assertEqual(view(drive(m, freeze_then(579), 800)), view(drive(a, freeze_then(579), 800)))
        self.assertEqual(m.holds, 0)

    def test_gap_index_released_after_freeze(self):
        h = gated()
        slots = drive(h, freeze_then(600) + [(615, 23)], 800)  # 23 is 155 ms late: past the grace, inside the hold
        at = {s.index: (s.at, s.concealed) for s in slots}
        self.assertEqual((at[23], at[30]), ((615, False), (640, False)))
        self.assertEqual(h.holds, 1)

    def test_one_hold_per_freeze_and_rearms_after_next_freeze(self):
        h = gated()
        ev = freeze_then(600) + [(600 + 20 * k, 30 + k) for k in range(1, 20)]  # resume on time to 49 at 980
        ev += [(1300, 65)]  # second silence 320 ms, 65 on time -> parked again (50-52 PLC), second hold
        drive(h, ev, 1500)
        self.assertEqual(h.holds, 2)

    def test_far_late_mid_and_reorder_unchanged(self):
        mid = {i: 2001 for i in range(700, 705)}  # 699 -> 705 arrival gap 120 ms
        sched = [(20 * i + mid.get(i, 0), i) for i in range(760)]
        reo = [(20 * i + (65 if i % 33 == 7 else 0), i) for i in range(400)]  # ~3 % delayed 65 ms
        for ev, until in ((sched, 15300), (reo, 8200)):
            a, m = gap_hold(0, adaptive=True), gated(adaptive=True)
            self.assertEqual(view(drive(m, ev, until)), view(drive(a, ev, until)))
            self.assertEqual(m.holds, 0)

    def test_far_late_sits_on_the_gate_boundary(self):
        # Documented limit: at ideal loopback far_late has 499 at 9980 and 509 at 10180 = exactly 200 ms with no
        # arrival, so a >= 200 gate still fires there (same real frames as A for W=40; 509 released 40 ms later).
        a, m = gap_hold(0, adaptive=True), gated(adaptive=True)
        ra, rm = drive(a, far_late_events(), 10600), drive(m, far_late_events(), 10600)
        self.assertEqual(m.holds, 1)
        self.assertEqual({s.index for s in rm if not s.concealed}, {s.index for s in ra if not s.concealed})
        self.assertEqual({s.index: s.at for s in rm}[509] - {s.index: s.at for s in ra}[509], 40)

    def test_adapter_reads_env_default_ungated(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("Z0LIVE_UPLINK_HYBRID_GAP_HOLD_FREEZE_MS", None)
            buf = AudioHybridJitterBuffer()
            self.assertEqual((buf.policy.gap_hold_freeze, buf.gap_hold_freeze_ms), (0, 0))
        for raw, want in (("200", 200), ("junk", 0), ("-5", 0)):
            with mock.patch.dict(os.environ, {"Z0LIVE_UPLINK_HYBRID_GAP_HOLD_FREEZE_MS": raw}):
                buf = AudioHybridJitterBuffer()
                self.assertEqual((buf.policy.gap_hold_freeze, buf.gap_hold_freeze_ms), (want, want), raw)


class HybridFlagTest(unittest.TestCase):
    def test_hybrid_mode_installs_hybrid(self):
        r = RTCRtpReceiver("audio", SimpleNamespace(state="new"))
        with mock.patch.dict(os.environ, {"Z0LIVE_UPLINK_DRAIN": "hybrid"}):
            self.assertEqual(mobile_live.uplink_drain_mode(), "hybrid")
            (jb,) = mobile_live.install_uplink_drain([SimpleNamespace(kind="audio", receiver=r)])
        self.assertIsInstance(jb, AudioHybridJitterBuffer)
        self.assertIs(r._RTCRtpReceiver__jitter_buffer, jb)

    def test_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("Z0LIVE_UPLINK_DRAIN", None)
            self.assertEqual(mobile_live.uplink_drain_mode(), "")


if __name__ == "__main__":
    unittest.main()
