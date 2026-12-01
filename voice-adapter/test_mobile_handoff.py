import asyncio
import json
from collections import deque
import unittest
from unittest.mock import patch

from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import mobile_handoff
import mobile_live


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
        self.handoff = mobile_handoff.Handoff(self, ("tek", "fixture", "org", "owner"))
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
        self.assertEqual(call.events, ["handoff.held", "handoff_expired"])

    async def test_discovery_only_lists_held_call_for_its_identity(self):
        call = CallFixture()
        app = web.Application()
        manager = mobile_live.Manager(None)
        manager.calls[call.id] = call
        app["manager"] = manager
        app.router.add_get(mobile_handoff.PATH, mobile_live.phone_handoff)
        app.router.add_post(mobile_handoff.PATH, mobile_live.phone_handoff)

        async def identity(request):
            user = request.headers.get("Authorization")
            if not user:
                raise web.HTTPUnauthorized()
            return {"provider": "fixture", "org_id": "org", "user_id": user}

        headers = {"Authorization": "owner", "X-Hermes-Profile": "tek"}
        with patch.object(mobile_live, "authenticate", identity), patch.dict(mobile_live.os.environ, {"Z0LIVE_ANDROID_HANDOFF_PROFILE": "tek"}):
            async with TestClient(TestServer(app)) as client:
                self.assertEqual((await client.get(mobile_handoff.PATH, headers=headers)).status, 404)
                call.handoff.hold("transport_closed")
                try:
                    self.assertEqual((await client.get(mobile_handoff.PATH)).status, 401)
                    other = dict(headers, Authorization="other")
                    self.assertEqual((await client.get(mobile_handoff.PATH, headers=other)).status, 404)
                    self.assertEqual((await client.post(mobile_handoff.PATH, headers=other,
                                                        json={"id": call.id, "sdp": "v=0"})).status, 404)
                    response = await client.get(mobile_handoff.PATH, headers=headers)
                    self.assertEqual(await response.json(), {"session": {"id": call.id}})
                finally:
                    await call.close("test_cleanup")
                    call.handoff.expiry.cancel()
