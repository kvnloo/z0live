"""R17 clock-d20 pacer (Z0LIVE_UPLINK_DRAIN=paced): one slot per 20 ms tick, PLC slot instead of a stall."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from aiortc import RTCRtpReceiver
from aiortc.codecs.opus import OpusDecoder
from aiortc.jitterbuffer import JitterFrame
from aiortc.rtp import RtpPacket

import mobile_live
from audio_pacer import AudioPacedJitterBuffer, OpusPacer, plc_packet


def packet(i, *, ssrc=111, pt=96, data=b"\x78opus"):
    p = RtpPacket(payload_type=pt, sequence_number=(65535 + i) & 0xFFFF,
                  timestamp=(0xFFFFFF00 + i * 960) & 0xFFFFFFFF, ssrc=ssrc)
    p._data = data
    return p


class PacerTest(unittest.TestCase):
    """Ported from R17 (evidence/R17/patch.diff, tests/test_audio_pacer.py)."""

    def test_wrap_reorder_and_duplicate(self):
        pacer = OpusPacer()
        self.assertIsNone(pacer.pull())
        self.assertTrue(pacer.add(packet(0)))
        self.assertTrue(pacer.add(packet(2)))
        self.assertFalse(pacer.add(packet(2)))
        for i in range(3):
            if i == 1:
                self.assertTrue(pacer.add(packet(1)))
            slot = pacer.pull()
            self.assertEqual(slot.timestamp, packet(i).timestamp)
            self.assertIsNotNone(slot.frame)

    def test_strict_deadline_and_no_ratcheting(self):
        for d in (20, 40, 60):
            with self.subTest(d=d):
                pacer = OpusPacer(d)
                pacer.add(packet(0))
                self.assertIsNotNone(pacer.pull().frame)
                for _ in range(d // 20 + 1):
                    self.assertIsNone(pacer.pull())
                for i in (1, 2, 3):
                    slot = pacer.pull()
                    self.assertEqual(slot.timestamp, packet(i).timestamp)
                    self.assertIsNone(slot.frame)
                    self.assertFalse(pacer.add(packet(i)))  # stale after concealment: ignored, no reset
                pacer.add(packet(4))
                self.assertIsNotNone(pacer.pull().frame)

    def test_arrival_at_expiry_tick_wins(self):
        pacer = OpusPacer()
        pacer.add(packet(0))
        pacer.pull()
        self.assertIsNone(pacer.pull())
        self.assertIsNone(pacer.pull())
        self.assertTrue(pacer.add(packet(1)))
        self.assertIsNotNone(pacer.pull().frame)

    def test_bounds_and_epoch_filter(self):
        pacer = OpusPacer(capacity=4)
        self.assertFalse(pacer.add(packet(0, data=b"")))
        self.assertTrue(pacer.add(packet(0)))
        self.assertFalse(pacer.add(packet(-1)))  # behind the head: ignored (the R15 guard, no reset)
        self.assertFalse(pacer.add(packet(1, ssrc=222)))
        self.assertFalse(pacer.add(packet(1, pt=97)))
        self.assertFalse(pacer.add(packet(4)))
        p = packet(1)
        p.timestamp += 1
        self.assertFalse(pacer.add(p))
        pacer.pull()
        self.assertTrue(pacer.add(packet(4)))

    def test_far_late_behind_head_ignored(self):
        pacer = OpusPacer()
        pacer.add(packet(0))
        for _ in range(120):
            pacer.pull()
        head = (pacer._seq, pacer._timestamp, pacer._head)
        self.assertFalse(pacer.add(packet(5)))  # ~2 s late: never resets the head
        self.assertEqual((pacer._seq, pacer._timestamp, pacer._head), head)
        self.assertEqual(pacer._pending, {})


class PacerTimerTest(unittest.IsolatedAsyncioTestCase):
    async def test_ingress_silence_and_cancellation(self):
        pacer = OpusPacer()
        output = asyncio.Queue()
        task = asyncio.create_task(pacer.run(output.put_nowait))
        try:
            await asyncio.sleep(0)
            self.assertTrue(output.empty())
            with self.assertRaises(RuntimeError):
                await pacer.run(output.put_nowait)
            pacer.add(packet(0))
            first = await asyncio.wait_for(output.get(), 2)
            second = await asyncio.wait_for(output.get(), 2)
            self.assertIsNotNone(first.frame)
            self.assertEqual(second.timestamp, packet(1).timestamp)
            self.assertIsNone(second.frame)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


class PlcPacketTest(unittest.TestCase):
    def test_toc_only_packet_decodes_to_20ms_plc(self):
        dec = OpusDecoder()
        frames = dec.decode(JitterFrame(plc_packet(0x7B), 0))  # code bits cleared: 1-byte code-0 = lost frame
        self.assertEqual(plc_packet(0x7B), b"\x78")
        self.assertEqual(sum(f.samples for f in frames), 960)


class PacedBufferTest(unittest.IsolatedAsyncioTestCase):
    async def test_emits_real_and_concealed_slots_on_the_clock(self):
        out = []
        buf = AudioPacedJitterBuffer(out.append)
        self.assertEqual(buf.add(packet(0)), (False, None))  # never hands a frame to the stock receiver path
        await asyncio.sleep(0.07)  # packet 1 never arrives: its slot is concealed on the clock
        buf.add(packet(1))  # stale by now: ignored
        buf.add(packet(2))
        await asyncio.sleep(0.05)
        buf.close()
        await asyncio.sleep(0)
        self.assertEqual(out[0].data, b"\x78opus")
        self.assertEqual(out[0].payload_type, 96)
        self.assertEqual(out[1].data, b"\x78")  # PLC request for packet 1's timestamp
        self.assertEqual(out[1].timestamp, packet(1).timestamp)
        self.assertIn(packet(1).timestamp, buf.concealed_ts)
        self.assertGreaterEqual(buf.counts["concealed"], 1)
        self.assertGreaterEqual(buf.counts["frames"], 1)
        self.assertTrue(buf.closed)
        n = len(out)
        await asyncio.sleep(0.05)
        self.assertEqual(len(out), n)  # the clock stops on close

    def test_shape(self):
        buf = AudioPacedJitterBuffer()
        self.assertEqual((buf.capacity, buf._prefetch, buf.guard), (16, 1, True))


class PacedFlagTest(unittest.TestCase):
    def test_paced_mode_installs_pacer(self):
        r = RTCRtpReceiver("audio", SimpleNamespace(state="new"))
        with mock.patch.dict(os.environ, {"Z0LIVE_UPLINK_DRAIN": "paced"}):
            self.assertEqual(mobile_live.uplink_drain_mode(), "paced")
            self.assertTrue(mobile_live.uplink_drain())
            (jb,) = mobile_live.install_uplink_drain([SimpleNamespace(kind="audio", receiver=r)])
        self.assertIsInstance(jb, AudioPacedJitterBuffer)
        self.assertIs(r._RTCRtpReceiver__jitter_buffer, jb)

    def test_default_off(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("Z0LIVE_UPLINK_DRAIN", None)
            self.assertEqual(mobile_live.uplink_drain_mode(), "")


if __name__ == "__main__":
    unittest.main()
