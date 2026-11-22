"""Opt-in phone-uplink clocked pacer (research lane R17 "clock-d20"); aiortc 1.14.0 only, default off.

Z0LIVE_UPLINK_DRAIN=paced. Guarded drain (R15) releases frames as fast as they become complete, so after a head hole
the output stalls and then bursts (F4c/F4d: worst pause ~310-330 ms under jitter/loss). The pacer instead runs a 20 ms
monotonic clock from the first accepted packet and releases one slot per tick. Each Opus RTP packet is a complete
20 ms frame, so it is released on the first tick it is present (no wait for a later timestamp to prove completion).
When the head packet is missing and more than the deadline (20 ms) past its slot, the tick emits a PLC request for
that timestamp (a TOC-only Opus packet, which libopus decodes as a lost frame) and the head advances: the output never
stalls on a hole. Packets behind the head (stale, already concealed, or far-late) are ignored with no reset, which is
the R15 guard applied to the pacer head. Duplicates, other SSRC/payload types, timestamp-inconsistent packets and
packets >= 16 ahead are ignored. One fixed SSRC, 20 ms frames, no DTX; a new source epoch needs a new buffer.

install() replaces the receiver's audio buffer like audio_drain.install: add() feeds the pacer and returns
(False, None); the clock task enqueues every slot itself onto the receiver's own decoder queue.
"""
import asyncio
from collections import Counter
from dataclasses import dataclass
from typing import Callable, Optional

import aiortc
from aiortc.jitterbuffer import JitterBuffer, JitterFrame

STEP_MS = 20
RTP_STEP = 960


def plc_packet(toc: int) -> bytes:
    """A 1-byte code-0 Opus packet with the source's config: libopus decodes the empty frame as a lost frame (PLC)."""
    return bytes([toc & 0xFC])


@dataclass(frozen=True)
class AudioSlot:
    timestamp: int
    frame: Optional[JitterFrame]  # None = conceal this timestamp


class OpusPacer:
    """Ported from R17 (evidence/R17/patch.diff, src/aiortc/audio_pacer.py), unchanged logic.

    The first accepted packet defines the RTP epoch. Call add on the same event loop as run; pull is also usable by
    an external clock. Do not drive pull and run together."""

    def __init__(self, deadline_ms: int = 20, capacity: int = 16) -> None:
        if deadline_ms < 0 or not 1 <= capacity < 32768:
            raise ValueError("invalid deadline or capacity")
        self._deadline_ms = deadline_ms
        self._capacity = capacity
        self._pending: dict = {}
        self._ready = asyncio.Event()
        self._source: Optional[tuple] = None
        self._seq = self._timestamp = self._head = self._tick = 0
        self._running = False

    def add(self, packet) -> bool:
        source = (packet.ssrc, packet.payload_type)
        data = getattr(packet, "_data", b"")
        if not data:
            return False
        if self._source is None:
            self._source = source
            self._seq, self._timestamp = packet.sequence_number, packet.timestamp
            self._ready.set()
        if source != self._source:
            return False
        delta = (packet.sequence_number - self._seq) & 0xFFFF
        if (delta >= self._capacity or packet.sequence_number in self._pending
                or packet.timestamp != (self._timestamp + RTP_STEP * delta) & 0xFFFFFFFF):
            return False
        self._pending[packet.sequence_number] = JitterFrame(data, packet.timestamp)
        return True

    def pull(self) -> Optional[AudioSlot]:
        if self._source is None:
            return None
        overdue = (self._tick - self._head) * STEP_MS > self._deadline_ms
        self._tick += 1
        frame = self._pending.pop(self._seq, None)
        if frame is None and not overdue:
            return None  # no output yet; keep the original absolute deadline
        slot = AudioSlot(self._timestamp, frame)
        self._seq = (self._seq + 1) & 0xFFFF
        self._timestamp = (self._timestamp + RTP_STEP) & 0xFFFFFFFF
        self._head += 1
        return slot

    async def run(self, emit: Callable[[AudioSlot], None]) -> None:
        """Tick until cancelled, including while ingress is silent; rephase after a missed tick instead of bursting."""
        if self._running:
            raise RuntimeError("pacer already running")
        self._running = True
        try:
            await self._ready.wait()
            loop = asyncio.get_running_loop()
            period = STEP_MS / 1000
            due = loop.time()
            while True:
                slot = self.pull()
                if slot is not None:
                    emit(slot)
                due += period
                now = loop.time()
                if due <= now:
                    due = now + period
                await asyncio.sleep(due - now)
        finally:
            self._running = False


class AudioPacedJitterBuffer(JitterBuffer):
    """Receiver-buffer adapter around OpusPacer: guard semantics (stale packets ignored, no reset), 20 ms clock."""

    def __init__(self, emit=None, deadline_ms: int = 20):
        super().__init__(capacity=16, prefetch=1)
        self.emit = emit
        self.guard = True
        self.paced = True
        self.pacer = OpusPacer(deadline_ms, capacity=16)
        self.closed = False
        self.counts = Counter()
        self.concealed_ts = []  # raw RTP timestamps of PLC slots (bench accounting)
        self._toc = None
        self._pt = None
        self._task = None

    def add(self, packet):
        if self.closed:
            return False, None
        if self.pacer.add(packet):
            self._toc = packet._data[0]
            self._pt = packet.payload_type
            self.counts["accepted"] += 1
            if self._task is None:
                self._task = asyncio.get_running_loop().create_task(self.pacer.run(self._slot))
        else:
            self.counts["ignored"] += 1
        return False, None

    def _slot(self, slot: AudioSlot):
        if self.closed:
            return
        if slot.frame is not None:
            self.counts["frames"] += 1
            data = slot.frame.data
        else:
            self.counts["concealed"] += 1
            self.concealed_ts.append(slot.timestamp)
            data = plc_packet(self._toc)
        frame = JitterFrame(data, slot.timestamp)
        frame.payload_type = self._pt
        if self.emit is not None:
            self.emit(frame)

    def close(self):
        self.closed = True
        if self._task is not None:
            self._task.cancel()


def install(receiver):
    """Replace the stock audio JitterBuffer of one not-yet-started aiortc 1.14.0 receiver; else return None."""
    if aiortc.__version__ != "1.14.0":
        return None
    prefix = "_RTCRtpReceiver__"
    fields = ("jitter_buffer", "kind", "started", "codecs", "decoder_thread", "decoder_queue", "timestamp_mapper")
    if not all(hasattr(receiver, prefix + field) for field in fields):
        return None

    def get(field):
        return getattr(receiver, prefix + field)

    jb = get("jitter_buffer")
    if get("kind") != "audio" or get("started") or type(jb) is not JitterBuffer or jb.capacity != 16:
        return None

    def emit(frame):
        if not get("decoder_thread"):
            return
        codec = get("codecs").get(frame.payload_type)
        if codec is None:
            return
        frame.timestamp = get("timestamp_mapper").map(frame.timestamp)
        get("decoder_queue").put((codec, frame))

    jb = AudioPacedJitterBuffer(emit)
    setattr(receiver, prefix + "jitter_buffer", jb)
    return jb
