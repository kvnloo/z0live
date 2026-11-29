"""Replaceable GPT-Live transport. The phone keeps its own peer and RTP clock."""
import asyncio
from fractions import Fraction
import json
import time

from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection
from aiortc.mediastreams import MediaStreamError
import av


LOUD = 500  # int16 peak: a candidate's unrouted output above this is speech, not codec noise


def loud(frame) -> bool:
    try:
        pcm = memoryview(bytes(frame.planes[0])).cast("h")
        return max(pcm, default=0) >= LOUD or -min(pcm, default=0) >= LOUD
    except (TypeError, ValueError, IndexError):
        return False


class Microphone(MediaStreamTrack):
    kind = "audio"

    def __init__(self, source, leg):
        super().__init__()
        self.source, self.leg = source, leg

    async def recv(self):
        frame = await self.source.recv()
        if self.leg.active:
            return frame
        silence = av.AudioFrame(format=frame.format.name, layout=frame.layout.name, samples=frame.samples)
        silence.pts, silence.time_base, silence.sample_rate = frame.pts, frame.time_base, frame.sample_rate
        for plane in silence.planes:
            plane.update(bytes(plane.buffer_size))
        return silence

    def stop(self):
        self.source.stop()
        super().stop()


class Speaker(MediaStreamTrack):
    kind = "audio"

    def __init__(self, source):
        super().__init__()
        self.source = source
        self.next_at = Fraction(0)

    async def recv(self):
        while True:
            source = self.source
            try:
                frame = await source.recv()
            except MediaStreamError:
                if source is self.source:
                    raise
                continue
            if source is self.source:
                break
        # The new provider starts its own RTP timestamps at zero.
        frame.time_base = Fraction(1, frame.sample_rate)
        frame.pts = int(self.next_at * frame.sample_rate)
        self.next_at += Fraction(frame.samples, frame.sample_rate)
        return frame


class SubscriptionLeg:
    def __init__(self, trace, received_event, failed, output, *, active=False):
        self.active = active
        self.trace = trace
        self.created = time.monotonic()
        self.expires = None
        self.peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.channel = self.peer.createDataChannel("oai-events")
        self.ready = asyncio.Event()
        self.media_ready = asyncio.Event()
        self.input = self.output = self.drain = None
        # A prewarmed candidate is seeded before it speaks. GPT-Live acknowledges every context item
        # (session.context.appended) and sometimes starts an unprompted reply ("Mm-h", a context echo) once
        # context lands; settled() says both are over, so a cutover never routes that to the phone.
        self.context_pending = 0
        self.reply_open = False
        self.offair_turns: set[str] = set()
        self.offair_said = ""
        self.acked_at = self.reply_done_at = self.loud_at = float("-inf")

        @self.peer.on("track")
        def track_received(track):
            if track.kind != "audio":
                return
            self.output = track
            if self.active:
                output(track)
            else:
                self.drain = asyncio.create_task(self.drain_candidate(track))

        @self.channel.on("message")
        def received(raw):
            try:
                event = json.loads(raw)
            except (TypeError, ValueError):
                return
            if not isinstance(event, dict):
                return
            self.observe(event)
            if event.get("type") == "session.started":
                session = event.get("session")
                expiry = session.get("expires_at") if isinstance(session, dict) else None
                if isinstance(expiry, (int, float)) and expiry > time.time():
                    self.expires = time.monotonic() + expiry - time.time()
                self.ready.set()
            if self.active:
                received_event(raw)

        @self.peer.on("connectionstatechange")
        def changed():
            state = self.peer.connectionState
            trace("peer.state", peer="provider", state=state)
            if self.active and state in ("failed", "closed"):
                failed("transport_" + state)

        @self.channel.on("close")
        def channel_closed():
            if self.active:
                failed("data_channel_closed")

    def attach(self, source):
        self.input = Microphone(source, self)
        self.peer.addTrack(self.input)

    def observe(self, event):
        kind = event.get("type")
        turn = event.get("turn") if isinstance(event.get("turn"), dict) else {}
        if not self.active and kind in ("session.started", "session.context.appended", "turn.created", "turn.done",
                                        "error", "session.closed"):
            # An inactive candidate's events never reach the call; trace them so a swap can be timed and debugged.
            self.trace("candidate.rx", type=kind, role=turn.get("role"), said=str(turn.get("transcript") or "")[:80],
                       pending=self.context_pending)
        if kind == "output_transcript.added" and not self.active:
            text = (event.get("item") or {}).get("text") if isinstance(event.get("item"), dict) else ""
            self.offair_said = (self.offair_said + (text if isinstance(text, str) else ""))[-2000:]
        if kind == "session.context.appended":
            self.context_pending = max(0, self.context_pending - 1)
            self.acked_at = time.monotonic()
        elif kind == "turn.created" and turn.get("role") == "assistant":
            self.reply_open = True
            if not self.active and turn.get("id"):
                self.offair_turns.add(turn["id"])  # never heard: its words must not reach the phone after cutover
        elif kind == "turn.done" and turn.get("role") == "assistant":
            self.reply_open = False
            self.reply_done_at = time.monotonic()

    def seed(self, event):
        """Send one context item to this transport and count it until the provider acknowledges it."""
        self.channel.send(json.dumps(event))
        if event.get("type") == "session.context.append":
            self.context_pending += 1

    def speaking(self, quiet=.3):
        """Unrouted candidate audio right now (its own reply to the seeded context)."""
        return time.monotonic() - self.loud_at < quiet

    def settled(self, quiet=.3, open_quiet=1.0):
        """Context acknowledged and the candidate's own reply over. GPT-Live's turn.done can trail the reply's
        last sound by >2 s (real endpoint 11-28); an open reply that has been silent for open_quiet counts as over."""
        now = time.monotonic()
        if self.context_pending or self.speaking(quiet):
            return False
        if self.reply_open:
            return now - max(self.loud_at, self.acked_at) >= open_quiet
        return now - max(self.acked_at, self.reply_done_at) >= quiet

    async def drain_candidate(self, track):
        try:
            while True:
                frame = await track.recv()
                self.media_ready.set()
                if loud(frame):
                    if time.monotonic() - self.loud_at > .5:
                        self.trace("candidate.audio_on")  # unrouted speech while prewarming
                    self.loud_at = time.monotonic()
        except MediaStreamError:
            pass

    def activate(self):
        if self.drain:
            self.drain.cancel()
        self.active = True

    async def close(self):
        self.active = False
        if self.drain:
            self.drain.cancel()
        if self.input:
            self.input.stop()
        if self.channel.readyState == "open":
            self.channel.send(json.dumps({"type": "session.close"}))
        await self.peer.close()

    def deadline(self, cap):
        return min(self.created + cap, self.expires or float("inf"))
