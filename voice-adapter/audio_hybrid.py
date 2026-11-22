"""Opt-in phone-uplink hybrid pacer (research lane R20); aiortc 1.14.0 only, default off.

Z0LIVE_UPLINK_DRAIN=hybrid. The R17 clocked pacer (F4e) costs one 20 ms tick on clean audio and conceals every frame
that misses a fixed deadline. The hybrid releases a ready head frame on arrival (no tick), and arms a deadline timer
only for a MISSING head: due = nominal slot time + low arrival phase + adaptive slack (36-50 ms from a 128-frame
offset history). At the deadline the slot becomes a PLC request (a TOC-only Opus packet, which libopus decodes as a
lost frame). At most 3 consecutive PLC slots, then it parks (no unbounded filler) and jumps over the outage on the
next fresh arrival. After a hole, ready frames go out in order at >= 5 ms spacing. Arrivals behind the head are
ignored with no reset (the R15 guard rule). One fixed SSRC/payload type, 20 ms frames, no DTX.

The Hybrid class below is R20's hybrid.py with the policy logic unchanged. AudioHybridJitterBuffer is the receiver
wrapper (R20 "aiortc patch notes"): add() validates and offers the packet with now = loop.time() in integer ms, then
services the policy; a loop.call_at timer services it again at the policy deadline. Every slot (real or PLC) goes
through the receiver's own decoder queue, like audio_pacer.install.
"""
import asyncio
import os
from collections import Counter, deque
from dataclasses import dataclass
from typing import Any, Optional

import aiortc
from aiortc.jitterbuffer import JitterBuffer, JitterFrame

from audio_pacer import RTP_STEP, plc_packet

# F4h: the adapter's deadline slack (min_wait = grace) is a fixed 90 ms: the p99 arrival offset above the minimum of
# the seeded bench shaper (transport_bench jitter25, seed 4100: 89.6 ms), not R20's adaptive 36-50 ms. A concealed
# late arrival is ignored before it can train the offset history, so the floor itself has to cover the tail.
SHAPER_SLACK_MS = 90

# F4i (H_F8): optional standing target delay D (ms), default 0 = off. With D > 0 a ready head is held until
# low arrival phase + index * 20 + D (a small playout buffer), and a missing head is concealed only at that target
# plus the slack above. Out of scope: the far-late park/jump path is unchanged.
DELAY_ENV = "Z0LIVE_UPLINK_HYBRID_DELAY_MS"


# F4j: Z0LIVE_UPLINK_HYBRID_DELAY_MS=adaptive selects an adaptive standing delay instead of a fixed D: D = 0 while the
# stream is clean; a reorder (index below the newest accepted) or a late head (> one period past its target) raises D
# at once to a rolling high quantile of recent event lateness + margin, clamped to 40-60 ms (R27 reorder-optimizer
# idea, simplified: no histogram cost). After a quiet hold D decays by 1 ms per released real frame, so shrinking only
# shortens inter-frame spacing and never opens a pause. Slack and park/jump are unchanged (far-late arrivals past the
# grace do not train it).
ADAPTIVE = "adaptive"


def adaptive_delay() -> bool:
    return os.environ.get(DELAY_ENV, "").strip().lower() == ADAPTIVE


def standing_delay_ms() -> int:
    """Z0LIVE_UPLINK_HYBRID_DELAY_MS as a non-negative int; unset or invalid (incl. "adaptive") = 0."""
    try:
        value = int(os.environ.get(DELAY_ENV, "0"))
    except ValueError:
        return 0
    return value if value > 0 else 0


# F4l (R33): optional one-shot gap hold at park exit (ms), default 0 = off. Started only when the pacer is parked, the
# next uncommitted index is absent and a later packet is buffered: instead of jumping to that later packet at once,
# wait up to W ms (one deadline, never refreshed) for the gap. An index inside the gap is accepted even past the grace
# and released at once; at expiry the pacer resumes at the oldest buffered frame. Grace, 3 PLC and oldest-first are
# unchanged.
GAP_HOLD_ENV = "Z0LIVE_UPLINK_HYBRID_GAP_HOLD_MS"


def gap_hold_ms() -> int:
    """Z0LIVE_UPLINK_HYBRID_GAP_HOLD_MS as a non-negative int; unset or invalid = 0 (off)."""
    try:
        value = int(os.environ.get(GAP_HOLD_ENV, "0"))
    except ValueError:
        return 0
    return value if value > 0 else 0


# F4m: optional freeze gate for the F4l gap hold (ms), default 0 = ungated (F4l). With G > 0 the hold may arm only
# when the park follows a freeze-like silence: no packet arrived for >= G ms (seen at the arrival that ends the
# silence, or while it is still running). Otherwise the pacer is exactly F4j (hold 0).
GAP_HOLD_FREEZE_ENV = "Z0LIVE_UPLINK_HYBRID_GAP_HOLD_FREEZE_MS"


def gap_hold_freeze_ms() -> int:
    """Z0LIVE_UPLINK_HYBRID_GAP_HOLD_FREEZE_MS as a non-negative int; unset or invalid = 0 (ungated)."""
    try:
        value = int(os.environ.get(GAP_HOLD_FREEZE_ENV, "0"))
    except ValueError:
        return 0
    return value if value > 0 else 0


@dataclass(frozen=True)
class Slot:
    index: int
    at: int
    concealed: bool
    payload: Any = None


class Hybrid:
    """offer(index, payload, now) for arrivals, then poll(now) when due.

    Use absolute monotonic times, unwrapped frame indices, and one event-loop
    owner. Batch simultaneous arrivals before polling. Dispatch at most one
    slot per poll. Read deadline again after every offer or poll. Create a new
    instance on an explicit stream discontinuity; discard its old timer.
    """

    def __init__(self, period=20, budget=3, guard=20, grace=50,
                 min_wait=36, catchup=5, window=32, history=128, warmup=8, rebase_run=3, rebase_slop=8, delay=0,
                 adaptive=False, adapt_min=40, adapt_max=60, adapt_margin=5, adapt_quantile=0.9, adapt_events=16,
                 adapt_hold=3000, adapt_step=1, gap_hold=0, gap_hold_freeze=0):
        if not (period >= catchup > 0 and budget > 0 and delay >= 0 and gap_hold >= 0 and gap_hold_freeze >= 0 and
                0 <= adapt_min <= adapt_max and adapt_margin >= 0 and 0 < adapt_quantile <= 1 and adapt_events > 0
                and adapt_hold >= 0 and adapt_step > 0 and
                grace >= min_wait >= guard >= 0 and window > 0 and
                history >= warmup > 0 and rebase_run >= 2 and 0 <= rebase_slop < period):
            raise ValueError("invalid tuning")
        self.period, self.budget, self.guard = period, budget, guard
        self.grace, self.min_wait, self.catchup = grace, min_wait, catchup
        self.window, self.warmup = window, warmup
        self.rebase_run, self.rebase_slop = rebase_run, rebase_slop
        self.delay = delay  # F4i standing target delay (ms); 0 = R20 release on arrival. F4j: current adaptive D
        self.adaptive = bool(adaptive)
        self.adapt_min, self.adapt_max, self.adapt_margin = adapt_min, adapt_max, adapt_margin
        self.adapt_quantile, self.adapt_hold, self.adapt_step = adapt_quantile, adapt_hold, adapt_step
        self.late_events = deque(maxlen=adapt_events)  # lateness (ms past the D=0 target) of recent events
        self.last_event = None
        self.raises = 0
        self.gap_hold = gap_hold  # F4l one-shot park-exit gap hold (ms); 0 = off
        self.hold_until = None  # active hold deadline (absolute ms)
        self.hold_end = None  # first index past the held gap; kept until the cursor passes it (one hold per gap)
        self.holds = 0
        self.gap_hold_freeze = gap_hold_freeze  # F4m freeze gate (ms with no arrival); 0 = ungated F4l hold
        self.last_arrival = None  # time of the newest offered packet (accepted or not)
        self.froze = False  # a silence >= gap_hold_freeze ended since the last real release
        self.high = None
        self.probe = None
        self.pending = {}
        self.offsets = deque(maxlen=history)
        self.next = None
        self.last_at = None
        self.last_plc = None
        self.run = 0
        self.skipped = 0
        self.ignored = 0
        self.now = None

    def _time(self, now):
        if self.now is not None and now < self.now:
            raise ValueError("clock went backwards")
        self.now = now

    def offer(self, index, payload, now):
        self._time(now)
        if (self.gap_hold_freeze and self.last_arrival is not None
                and now - self.last_arrival >= self.gap_hold_freeze):
            self.froze = True  # F4m: this arrival ends a freeze-like silence
        self.last_arrival = now
        if self.next is None:
            self.next = index
        if index < self.next or index in self.pending:
            self.ignored += 1
            return False
        offset = now - index * self.period
        # A parked stream does not replay a stale freeze backlog. Use the
        # existing reference before adding the candidate to the estimator.
        parked = self.run >= self.budget
        held = self.hold_until is not None and now < self.hold_until and self.next <= index < self.hold_end
        if parked and not held and offset > min(self.offsets) + self.grace:
            # Distinguish a sustained phase step from a batch of stale packets:
            # require adjacent indices AND approximately real-time progression.
            if self.pending:
                self.ignored += 1
                return False
            prev = self.probe
            count = (prev[2] + 1 if prev is not None and index == prev[0] + 1
                     and abs(offset - prev[1]) <= self.rebase_slop else 1)
            self.probe = (index, offset, count)
            if count < self.rebase_run:
                self.ignored += 1
                return False
            self.offsets.clear()
        if index - self.next >= self.window:
            if not parked or self.pending:
                self.ignored += 1
                return False
            self.skipped += index - self.next
            self.next = index
        self.probe = None
        self.pending[index] = payload
        if self.adaptive:
            self._observe(index, offset, now)
        if not self.offsets or offset <= min(self.offsets) + self.grace:
            self.offsets.append(offset)
        self._start_hold(now)
        return True

    def _start_hold(self, now):
        """F4l: arm the one-shot gap hold when parked, the next index is absent and a later packet is buffered."""
        if (self.gap_hold and self.hold_end is None and self.run >= self.budget and self.pending
                and self.next not in self.pending and self._after_freeze(now)):
            self.hold_until = now + self.gap_hold
            self.hold_end = min(self.pending)
            self.holds += 1

    def _after_freeze(self, now):
        """F4m: ungated (0), or no packet arrived for >= the gate before this park (ended or still running)."""
        if not self.gap_hold_freeze:
            return True
        return self.froze or (self.last_arrival is not None and now - self.last_arrival >= self.gap_hold_freeze)

    def _holding(self):
        return self.hold_until is not None and bool(self.pending) and self.next not in self.pending

    def _observe(self, index, offset, now):
        """F4j: classify one accepted arrival; raise D at once on a reorder or a late head."""
        reordered = self.high is not None and index < self.high
        self.high = index if self.high is None else max(self.high, index)
        if not self.offsets:
            return
        late = offset - min(self.offsets)
        if late > self.grace:  # far-late / post-park path: not a sizing sample (R27; F4k scope)
            return
        if not ((reordered and late > self.delay) or late > self.delay + self.period):
            return
        self.late_events.append(late)
        s = sorted(self.late_events)
        q = s[min(len(s) - 1, int(self.adapt_quantile * len(s)))]
        target = min(self.adapt_max, max(self.adapt_min, q + self.adapt_margin))
        self.delay = max(self.delay, target)
        self.last_event = now
        self.raises += 1

    @property
    def deadline(self):
        if self.next is None:
            return None
        service = self.now if self.last_at is None else self.last_at + self.catchup
        if self._holding():
            return max(self.now, service, self.hold_until)  # F4l: wait for the gap, then resume at the oldest
        if self.next in self.pending or (self.run >= self.budget and self.pending):
            ready = max(self.now, service)
            if self.delay and self.next in self.pending:
                # F4i: hold a ready head until its standing target (low phase + slot + D).
                ready = max(ready, self.next * self.period + min(self.offsets) + self.delay)
            return ready
        if self.run >= self.budget:
            return None
        lo = min(self.offsets)
        delay = self.grace
        if len(self.offsets) >= self.warmup:
            delay = min(self.grace, max(self.min_wait, max(self.offsets) - lo + self.guard))
        due = self.next * self.period + lo + self.delay + delay
        if self.last_plc is not None:
            due = max(due, self.last_plc + self.period)
        return max(self.now, service, due)

    def poll(self, now):
        self._time(now)
        if self.deadline != now:
            return None
        if self._holding() or (self.run >= self.budget and self.next not in self.pending):
            target = min(self.pending)
            self.skipped += target - self.next
            self.next = target
            self.hold_until = None  # F4l: expired (one-shot; hold_end blocks a re-arm until the gap is passed)
        i = self.next
        self.next += 1
        self.last_at = now
        if self.hold_end is not None and self.next >= self.hold_end:
            self.hold_until = self.hold_end = None  # gap passed: a later park may hold again
        if i in self.pending:
            self.run = 0
            self.last_plc = None
            self.froze = False  # F4m: a real frame ends the freeze episode
            if (self.adaptive and self.delay and self.last_event is not None
                    and now - self.last_event >= self.adapt_hold):
                self.delay = max(0, self.delay - self.adapt_step)  # F4j decay: next target 1 ms earlier, no gap
            return Slot(i, now, False, self.pending.pop(i))
        self.run += 1
        self.last_plc = now
        self._start_hold(now)
        return Slot(i, now, True)


def _ms(loop) -> int:
    return int(loop.time() * 1000 + 1e-6)


class AudioHybridJitterBuffer(JitterBuffer):
    """Receiver-buffer adapter around Hybrid: arrival-driven release, deadline timer for a missing head, typed PLC."""

    def __init__(self, emit=None, **tuning):
        super().__init__(capacity=16, prefetch=1)
        self.emit = emit
        self.guard = True
        self.paced = False
        self.hybrid = True
        self.policy = Hybrid(**{"min_wait": SHAPER_SLACK_MS, "grace": SHAPER_SLACK_MS,
                                "delay": standing_delay_ms(), "adaptive": adaptive_delay(),
                                "gap_hold": gap_hold_ms(), "gap_hold_freeze": gap_hold_freeze_ms(), **tuning})
        self.gap_hold_ms = self.policy.gap_hold
        self.gap_hold_freeze_ms = self.policy.gap_hold_freeze
        self.slack_ms = self.policy.min_wait
        self.delay_ms = ADAPTIVE if self.policy.adaptive else self.policy.delay
        self.closed = False
        self.counts = Counter()
        self.concealed_ts = []  # raw RTP timestamps of PLC slots (bench accounting)
        self.handle = None
        self.timer_late_ms = []  # callback lateness vs the armed deadline (bounded, diagnostics)
        self._source: Optional[tuple] = None
        self._seq0 = self._ts0 = 0
        self._last = 0  # unwrapped index of the newest accepted packet
        self._toc = None
        self._pt = None
        self._due = None

    def index(self, packet) -> Optional[int]:
        """Unwrapped frame index from the extended sequence number, checked against the RTP timestamp; None = reject."""
        data = getattr(packet, "_data", b"")
        if not data:
            return None
        source = (packet.ssrc, packet.payload_type)
        if self._source is None:
            self._source = source
            self._seq0, self._ts0 = packet.sequence_number, packet.timestamp
            return 0
        if source != self._source:
            return None
        d = ((packet.sequence_number - self._seq0 - self._last + 32768) & 0xFFFF) - 32768
        i = self._last + d
        if packet.timestamp != (self._ts0 + RTP_STEP * i) & 0xFFFFFFFF:
            return None
        return i

    def add(self, packet):
        if self.closed:
            return False, None
        loop = asyncio.get_running_loop()
        i = self.index(packet)
        if i is not None and self.policy.offer(i, packet._data, _ms(loop)):
            self._last = max(self._last, i)
            self._toc = packet._data[0]
            self._pt = packet.payload_type
            self.counts["accepted"] += 1
        else:
            self.counts["ignored"] += 1
        self._service(loop)
        return False, None

    def _service(self, loop):
        if self.closed or self.policy.next is None:
            return
        now = _ms(loop)
        while True:
            due = self.policy.deadline
            if due is None or due > now:
                break
            slot = self.policy.poll(now)
            if slot is None:
                break
            self._dispatch(slot)
        self._arm(loop, self.policy.deadline, now)

    def _arm(self, loop, due, now):
        if self.handle is not None:
            if due == self._due:
                return
            self.handle.cancel()
            self.handle = None
        self._due = due
        if due is not None and due > now:
            self.handle = loop.call_at(due / 1000, self._fire, due)

    def _fire(self, due):
        self.handle = None
        self._due = None
        if self.closed:
            return
        loop = asyncio.get_running_loop()
        if len(self.timer_late_ms) < 4096:
            self.timer_late_ms.append(loop.time() * 1000 - due)
        self._service(loop)

    def _dispatch(self, slot: Slot):
        ts = (self._ts0 + RTP_STEP * slot.index) & 0xFFFFFFFF
        if slot.concealed:
            self.counts["concealed"] += 1
            self.concealed_ts.append(ts)
            data = plc_packet(self._toc)
        else:
            self.counts["frames"] += 1
            data = slot.payload
        frame = JitterFrame(data, ts)
        frame.payload_type = self._pt
        if self.emit is not None:
            self.emit(frame)

    def close(self):
        self.closed = True
        if self.handle is not None:
            self.handle.cancel()
            self.handle = None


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

    jb = AudioHybridJitterBuffer(emit)
    setattr(receiver, prefix + "jitter_buffer", jb)
    return jb
