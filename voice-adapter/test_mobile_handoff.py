import asyncio
import json
from collections import deque
import unittest
from unittest.mock import patch

from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import dashboard_proxy
import mobile_handoff
import mobile_live


PRINCIPAL = ("tek", "owner@example.com", "100.0.0.7")
PHONE = {"X-Hermes-Profile": "tek", "Tailscale-User-Login": "owner@example.com", "X-Forwarded-For": "100.0.0.7"}


async def connect(server, client):
    """Negotiate a real loopback WebRTC call: client offers, server answers."""
    connected = asyncio.Event()
    server.on("connectionstatechange", lambda: server.connectionState == "connected" and connected.set())
    await client.setLocalDescription(await client.createOffer())
    await server.setRemoteDescription(client.localDescription)
    await server.setLocalDescription(await server.createAnswer())
    await client.setRemoteDescription(server.localDescription)
    await asyncio.wait_for(connected.wait(), 5)


def replacement_peer():
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    peer.addTrack(AudioStreamTrack())
    dc = peer.createDataChannel("oai-events")
    events = asyncio.Queue()
    dc.on("message", events.put_nowait)
    dc.on("open", lambda: dc.send('{"type":"handoff.ready"}'))
    return peer, events


class CallFixture:
    id = "original-call"
    closed = False
    muted = False

    def __init__(self):
        self.mobile = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.mobile_dc = None
        self.to_mobile = deque([{"type": "old-reply"}])
        self.events = []
        self.provider, self.transcript, self.ledger = object(), [], {}
        self.handoff = mobile_handoff.Handoff(self, PRINCIPAL)
        self.handoff.downlink(AudioStreamTrack())
        self.handoff.negotiated = True

    def trace(self, event, **kw):
        self.events.append(event)

    def message(self, raw, from_provider):
        self.events.append(json.loads(raw)["type"])

    spawn = staticmethod(asyncio.create_task)

    async def close(self, reason):
        self.closed = True
        self.events.append(reason)
        await self.handoff.close()
        await self.mobile.close()


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_webrtc_replaces_only_the_phone(self):
        call = CallFixture()
        original = call.mobile
        original_state = call.provider, call.transcript, call.ledger
        call.transcript.append("planted context")
        call.ledger["ask"] = "pending"
        replacement = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        replacement.addTrack(AudioStreamTrack())
        dc = replacement.createDataChannel("oai-events")
        events = asyncio.Queue()
        speaker = asyncio.Future()
        mic = call.handoff.uplink
        dc.on("message", events.put_nowait)
        replacement.on("track", speaker.set_result)
        dc.on("open", lambda: dc.send('{"type":"handoff.ready"}'))
        try:
            self.assertTrue(call.handoff.hold("client_closed"))
            self.assertTrue(call.handoff.hold("transport_closed"))
            self.assertFalse(call.closed)
            before = await mic.recv()
            await replacement.setLocalDescription(await replacement.createOffer())
            answer = await call.handoff.offer(replacement.localDescription.sdp)
            with self.assertRaises(RuntimeError):
                await call.handoff.offer(replacement.localDescription.sdp)
            await replacement.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
            self.assertEqual(json.loads(await asyncio.wait_for(events.get(), 3)), {"type": "handoff.resumed"})
            track = await asyncio.wait_for(speaker, 3)
            self.assertGreater((await asyncio.wait_for(track.recv(), 3)).samples, 0)
            after = await asyncio.wait_for(mic.recv(), 3)
            self.assertGreater(after.pts * after.time_base, before.pts * before.time_base)
            self.assertEqual(original.connectionState, "closed")
            self.assertIsNot(call.mobile, original)
            for old, new in zip(original_state, (call.provider, call.transcript, call.ledger)):
                self.assertIs(old, new)
            self.assertEqual(call.ledger, {"ask": "pending"})
            self.assertEqual(call.transcript, ["planted context"])
            self.assertEqual(call.events, ["handoff.held", "handoff.resumed"])
            self.assertFalse(call.handoff.available(True))
            self.assertTrue(events.empty())
        finally:
            await call.close("test_cleanup")
            await replacement.close()

    async def test_unclaimed_call_expires_and_closes(self):
        call = CallFixture()
        with patch.object(mobile_handoff, "HOLD_SECONDS", 0):
            call.handoff.hold("transport_closed")
            await asyncio.wait_for(call.handoff.expiry, 2)
        self.assertTrue(call.closed)
        # Closing with the original reason keeps the desktop continuation for an unclaimed call.
        self.assertEqual(call.events, ["handoff.held", "handoff.expired", "transport_closed"])

    async def test_home_takes_over_a_muted_connected_peer_only_when_the_phone_left(self):
        call = CallFixture()
        hermes_app = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        hermes_app.addTrack(AudioStreamTrack())
        call.mobile.addTrack(AudioStreamTrack())
        original = call.mobile
        replacement, events = replacement_peer()
        try:
            await connect(original, hermes_app)
            self.assertFalse(call.handoff.available(True))  # live and unmuted: never a takeover
            call.muted = True  # Home: the Hermes app mutes its mic and keeps the peer
            self.assertFalse(call.handoff.available(False))  # a click inside Hermes is not leaving it
            self.assertTrue(call.handoff.available(True))
            await replacement.setLocalDescription(await replacement.createOffer())
            answer = await call.handoff.offer(replacement.localDescription.sdp, left=True)
            self.assertEqual(original.connectionState, "connected")  # the old leg plays until the new one is ready
            await replacement.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
            self.assertEqual(json.loads(await asyncio.wait_for(events.get(), 3)), {"type": "handoff.resumed"})
            for _ in range(50):
                if original.connectionState == "closed":
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(original.connectionState, "closed")
            self.assertIsNot(call.mobile, original)
            self.assertFalse(call.muted)
            self.assertFalse(call.closed)
            self.assertEqual(call.events, ["handoff.resumed"])
        finally:
            await call.close("test_cleanup")
            await replacement.close()
            await hermes_app.close()

    async def test_owner_returning_before_ready_keeps_the_original_peer(self):
        call = CallFixture()
        hermes_app = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        hermes_app.addTrack(AudioStreamTrack())
        call.mobile.addTrack(AudioStreamTrack())
        original = call.mobile
        replacement = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        replacement.addTrack(AudioStreamTrack())
        dc = replacement.createDataChannel("oai-events")
        try:
            await connect(original, hermes_app)
            call.muted = True
            await replacement.setLocalDescription(await replacement.createOffer())
            answer = await call.handoff.offer(replacement.localDescription.sdp, left=True)
            call.muted = False  # the owner went back to Hermes and unmuted
            opened = asyncio.Event()
            dc.on("open", opened.set)
            await replacement.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
            await asyncio.wait_for(opened.wait(), 3)
            dc.send('{"type":"handoff.ready"}')
            for _ in range(50):
                if replacement.connectionState == "closed" or call.handoff.candidate is None:
                    break
                await asyncio.sleep(0.02)
            self.assertIsNone(call.handoff.candidate)
            self.assertIs(call.mobile, original)
            self.assertEqual(original.connectionState, "connected")
            self.assertFalse(call.handoff.resumed)
        finally:
            await call.close("test_cleanup")
            await replacement.close()
            await hermes_app.close()

    async def test_discovery_only_lists_held_call_for_its_identity(self):
        # The long-running dashboard proxy only sends its fixed voice paths to the adapter slot.
        self.assertIn(mobile_handoff.PATH.split("?")[0], dashboard_proxy.VOICE_PATHS)
        call = CallFixture()
        app = web.Application()
        manager = mobile_live.Manager(None)
        manager.calls[call.id] = call
        app["manager"] = manager
        app.router.add_get("/api/audio/voice-live/session", mobile_live.phone_handoff)
        app.router.add_post("/api/audio/voice-live/session", mobile_live.session)
        with patch.dict(mobile_live.os.environ, {"Z0LIVE_ANDROID_HANDOFF_PROFILE": "tek"}), \
                patch.object(mobile_live, "profile_name", lambda raw: raw if raw in ("tek", "z0") else ""):
            async with TestClient(TestServer(app)) as client:
                self.assertEqual((await client.get(mobile_handoff.PATH, headers=PHONE)).status, 404)
                call.handoff.hold("transport_closed")
                try:
                    self.assertEqual((await client.get(mobile_handoff.PATH)).status, 404)
                    for other in (dict(PHONE, **{"Tailscale-User-Login": "guest@example.com"}),
                                  dict(PHONE, **{"X-Forwarded-For": "100.0.0.9"}),
                                  dict(PHONE, **{"X-Hermes-Profile": "z0"})):
                        self.assertEqual((await client.get(mobile_handoff.PATH, headers=other)).status, 404)
                        self.assertEqual((await client.post(mobile_handoff.PATH, headers=other,
                                                            json={"id": call.id, "sdp": "v=0"})).status, 404)
                    response = await client.get(mobile_handoff.PATH, headers=PHONE)
                    self.assertEqual(await response.json(), {"session": {"id": call.id}})
                finally:
                    await call.close("test_cleanup")
                    call.handoff.expiry.cancel()
