"""Preview: replace the phone peer of a live GPT-Live call, not its provider or Call.

Two departures are attachable. Held: the Hermes app closed its peer or sent session.close (X); the call
waits HOLD_SECONDS for a replacement. Parked: the Hermes app muted its mic but kept the peer (Home); only a
replacement that reports the phone left the Hermes app may take it over, and the old peer is closed only
once the replacement is ready, so the downlink never pauses for discovery."""
import asyncio
from fractions import Fraction

import av
from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRelay
from aiortc.mediastreams import MediaStreamError

HOLD_SECONDS = 20
PATH = "/api/audio/voice-live/session?handoff=1"  # the dashboard proxy already routes /session to the slot


class Uplink(MediaStreamTrack):
    kind = "audio"

    def __init__(self):
        super().__init__()
        self.source = self.reading = None
        self.next_at = Fraction(0)

    def attach(self, source):
        self.source = source
        if self.reading:
            self.reading.cancel()

    async def recv(self):
        while self.readyState == "live":
            source = self.source
            if source is None:
                await asyncio.sleep(0.020)
                if self.source is not None:
                    continue
                frame = av.AudioFrame(format="s16", layout="stereo", samples=960)
                frame.sample_rate = 48000
                frame.planes[0].update(bytes(frame.planes[0].buffer_size))
            else:
                self.reading = asyncio.create_task(source.recv())
                try:
                    frame = await self.reading
                except asyncio.CancelledError:
                    if source is self.source:
                        raise
                    continue
                except MediaStreamError:
                    if source is self.source:
                        self.source = None
                    continue
                finally:
                    self.reading = None
                if source is not self.source:
                    continue
            frame.time_base = Fraction(1, frame.sample_rate)
            frame.pts = int(self.next_at * frame.sample_rate)
            self.next_at += Fraction(frame.samples, frame.sample_rate)
            return frame
        raise MediaStreamError

    def stop(self):
        super().stop()
        self.attach(None)


class Downlink(MediaStreamTrack):
    kind = "audio"

    def __init__(self):
        super().__init__()
        self.ready = asyncio.Event()
        self.source = None

    def start(self, source):
        self.source = source
        self.ready.set()

    async def recv(self):
        await self.ready.wait()
        if self.readyState != "live":
            raise MediaStreamError
        return await self.source.recv()

    def stop(self):
        super().stop()
        if self.source:
            self.source.stop()
        self.ready.set()


class Handoff:
    def __init__(self, call, identity):
        self.call, self.identity = call, identity
        self.uplink = Uplink()
        self.relay = MediaRelay()
        self.output = None
        self.expiry = None
        self.reason = None
        self.departed_peer = None
        self.candidate = None
        self.resumed = False
        self.negotiated = False

    def downlink(self, output):
        self.output = output
        return self.relay.subscribe(output, buffered=False)

    def hold(self, reason):
        if self.call.closed or not self.negotiated or self.resumed or not self.output:
            return False
        if self.expiry is None:
            self.reason = reason
            self.departed_peer = self.call.mobile
            self.uplink.attach(None)
            self.call.mobile_dc = None
            self.call.to_mobile.clear()
            self.call.trace("handoff.held", reason=reason)
            self.expiry = self.call.spawn(self.expire())
            self.call.spawn(self.departed_peer.close())
        return True

    @property
    def held(self):
        # hold() already detached the old peer's media and is closing it; waiting for "closed" only races.
        return self.expiry is not None and not self.call.closed and not self.resumed

    @property
    def parked(self):
        return (self.expiry is None and not self.call.closed and not self.resumed and self.negotiated
                and self.output is not None and self.call.muted and self.call.mobile.connectionState == "connected")

    def available(self, left):
        return self.candidate is None and (self.held or (left and self.parked))

    async def expire(self):
        await asyncio.sleep(HOLD_SECONDS)
        self.call.trace("handoff.expired")
        await self.call.close(self.reason)  # the original reason, so the desktop continuation still runs

    async def offer(self, sdp, left=False):
        if not self.available(left):
            raise RuntimeError("Call is not available for handoff")
        peer = self.candidate = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        mic = channel = None
        output = Downlink()

        @peer.on("track")
        def track_received(track):
            nonlocal mic
            if track.kind == "audio":
                mic = track

        @peer.on("datachannel")
        def channel_received(dc):
            nonlocal channel
            if channel is not None or dc.label != "oai-events":
                dc.close()
                return
            channel = dc

            @dc.on("message")
            def received(raw):
                if self.resumed and self.call.mobile is peer and not self.call.closed:
                    self.call.message(raw, False)
                elif raw == '{"type":"handoff.ready"}' and self.candidate is peer and not self.call.closed:
                    if not (self.held or self.parked):  # the owner came back to the Hermes app meanwhile
                        self.candidate = None
                        self.call.spawn(peer.close())
                        return
                    if self.expiry is None:  # parked: retire the Hermes app's peer only now
                        self.departed_peer = self.call.mobile
                        self.reason = "parked"
                        self.call.spawn(self.departed_peer.close())
                    else:
                        self.expiry.cancel()
                    self.call.mobile = peer
                    self.call.mobile_dc = dc
                    self.call.to_mobile.clear()
                    self.call.muted = False
                    self.uplink.attach(mic)
                    output.start(self.relay.subscribe(self.output, buffered=False))
                    self.resumed = True
                    self.candidate = None
                    self.call.trace("handoff.resumed", departure=self.reason)
                    dc.send('{"type":"handoff.resumed"}')

            @dc.on("close")
            def channel_closed():
                if self.call.mobile is peer and not self.call.closed:
                    self.call.spawn(self.call.close("resumed_transport_closed"))

        @peer.on("connectionstatechange")
        async def changed():
            if peer.connectionState in ("closed", "failed"):
                if self.call.mobile is peer:
                    self.call.spawn(self.call.close("resumed_transport_closed"))
                elif self.candidate is peer:
                    self.candidate = None
                    output.stop()
                    await peer.close()

        try:
            await peer.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
            if mic is None:
                raise ValueError("An audio track is required")
            peer.addTrack(output)
            await peer.setLocalDescription(await peer.createAnswer())
            return peer.localDescription.sdp
        except BaseException:
            if self.candidate is peer:
                self.candidate = None
            output.stop()
            await peer.close()
            raise

    async def close(self):
        self.uplink.stop()
        if self.candidate:
            peer, self.candidate = self.candidate, None
            await peer.close()
        if self.output:
            self.output.stop()
