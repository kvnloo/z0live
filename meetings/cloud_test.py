import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from meetings import web
from meetings.server import mint

ORIGIN = 'https://guests.example.com'
PRIVATE = 'https://studio.example.ts.net:9443'
STATE = {'owner': 'test-owner', 'room': 'test-room', 'url': 'wss://test-project.livekit.cloud',
         'mode': 'cloud', 'ip': '100.64.0.11'}
KEYS = {'key': 'fixture-key', 'secret': 'fixture-signing-key-only'}


class CloudWebTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, origin, **kw):
        client = TestClient(TestServer(web.create_app(state=STATE, keys=KEYS, origin=origin, **kw)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def headers(self, origin, role, ident):
        jwt = mint(KEYS['key'], KEYS['secret'], ident, STATE['room'], role)
        return {'Host': urlsplit(origin).netloc, 'Authorization': 'Bearer ' + jwt}

    async def test_public_service_validates_guest_and_has_no_owner_routes(self):
        guest = await self.open(ORIGIN, public_guest=True)
        headers = self.headers(ORIGIN, 'full', 'guest-example')
        async with guest.get('/', headers=headers) as r:
            self.assertEqual(r.status, 200)
            self.assertIn('wss://*.livekit.cloud', r.headers['Content-Security-Policy'])
            self.assertIn('GUEST INVITE', await r.text())
        async with guest.get('/api/session', headers=headers) as r:
            self.assertEqual(r.status, 200)
            info = await r.json()
            self.assertEqual(info['livekitUrl'], STATE['url'])
            self.assertTrue(info['canPublish'])
            self.assertFalse(info['notes'])
        for route in ('/api/notes', '/api/approvals', '/rtc/v1', '/meetings/owner/test-room'):
            async with guest.get(route, headers=headers) as r:
                self.assertEqual(r.status, 404, route)
        owner = self.headers(ORIGIN, 'owner', STATE['owner'])
        async with guest.get('/api/session', headers=owner) as r:
            self.assertEqual(r.status, 403)
        async with guest.get('/api/session', headers={'Host': headers['Host']}) as r:
            self.assertEqual(r.status, 401)
        async with guest.get('/', headers={**headers, 'Origin': 'https://other.example.com'}) as r:
            self.assertEqual(r.status, 403)

    async def test_private_cloud_owner_notes_still_need_network_and_signed_owner(self):
        private = await self.open(PRIVATE, notes=lambda _: {'notes': []})
        owner = self.headers(PRIVATE, 'owner', STATE['owner'])
        guest = self.headers(PRIVATE, 'view', 'guest-example')
        async with private.get('/api/notes', headers=owner) as r:
            self.assertEqual(r.status, 403)
        with patch('meetings.web._tailnet_request', return_value=True):
            async with private.get('/api/notes', headers=guest) as r:
                self.assertEqual(r.status, 403)
            async with private.get('/api/notes', headers=owner) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(await r.json(), {'notes': []})

    async def test_cloud_invite_is_guest_only_and_keeps_bearer_out_of_request(self):
        result = web.issue_cloud_invite(STATE, KEYS, ORIGIN, role='view')
        link = urlsplit(result['link'])
        self.assertEqual(link.netloc, 'guests.example.com')
        self.assertFalse(link.query)
        bearer = parse_qs(link.fragment)['token'][0]
        claims = web.verify_token(bearer, KEYS, STATE)
        self.assertFalse(claims['video']['canPublish'])
        self.assertNotEqual(claims['sub'], STATE['owner'])
        with self.assertRaises(ValueError):
            web.issue_cloud_invite(STATE, KEYS, ORIGIN, role='owner')
        with self.assertRaises(ValueError):
            await self.open(ORIGIN, public_guest=True, notes=lambda _: {})
        with self.assertRaises(ValueError):
            web.issue_cloud_invite({**STATE, 'url': 'wss://untrusted.example.com'}, KEYS, ORIGIN)
