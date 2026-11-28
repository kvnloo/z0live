import hashlib
import importlib.util
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from meetings.server import mint
from meetings.web import _tailnet_request, create_app, issue_invite, start_web, verify_token

KEYS = {'key': 'test', 'secret': 'test-only-signing-key'}
STATE = {'owner': 'kevin', 'room': 'test-room', 'mode': 'tailnet',
         'ip': '100.64.0.11', 'url': 'ws://100.64.0.11:7880', 'port': 7880}
ORIGIN = 'https://studio.example.ts.net:9443'


def token(role, *, identity='kevin', room=STATE['room'], now=None, ttl_s=300):
    return mint(KEYS['key'], KEYS['secret'], identity, room, role, now=now, ttl_s=ttl_s)


class InviteTests(unittest.TestCase):
    def setUp(self):
        self.meeting = SimpleNamespace(state=lambda: STATE, owns=lambda *_: True, keys=lambda: KEYS)

    def test_view_link_has_signed_subscription_only_grant_and_fragment(self):
        result = issue_invite(self.meeting, ORIGIN, 'kevin')
        link = urlsplit(result['link'])
        self.assertFalse(link.query)
        bearer = parse_qs(link.fragment)['token'][0]
        claims = verify_token(bearer, KEYS, STATE)
        self.assertEqual(claims['attributes']['hermes.role'], 'view')
        self.assertTrue(claims['video']['canSubscribe'])
        self.assertFalse(claims['video']['canPublish'])
        self.assertFalse(claims['video']['canPublishData'])
        self.assertNotEqual(claims['sub'], STATE['owner'])
        self.assertNotIn('token', result)

    def test_same_display_name_gets_distinct_full_identities(self):
        a = issue_invite(self.meeting, ORIGIN, 'Guest', 'full')
        b = issue_invite(self.meeting, ORIGIN, 'Guest', 'full')
        self.assertNotEqual(a['identity'], b['identity'])
        claims = verify_token(parse_qs(urlsplit(a['link']).fragment)['token'][0], KEYS, STATE)
        self.assertEqual(claims['name'], 'Guest')
        self.assertTrue(claims['video']['canPublish'])

    def test_owner_invites_and_non_private_origins_refused(self):
        with self.assertRaises(ValueError):
            issue_invite(self.meeting, ORIGIN, role='owner')
        for origin in ('http://studio.example.ts.net', 'https://example.com',
                       'https://studio.example.ts.net/#anything'):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                issue_invite(self.meeting, origin)

    def test_owner_signature_identity_room_and_expiry_checked(self):
        good = token('owner', now=100)
        self.assertEqual(verify_token(good, KEYS, STATE, now=101)['sub'], 'kevin')
        for bad in (good[:-2] + 'aa', token('owner', identity='guest-mallory', now=100),
                    token('view', now=100), token('owner', room='other', now=100),
                    token('owner', now=1000), token('owner', now=0, ttl_s=25), token('bot', now=100)):
            with self.subTest(last=bad[-5:]), self.assertRaises(ValueError):
                verify_token(bad, KEYS, STATE, now=101)


@unittest.skipUnless(importlib.util.find_spec('aiohttp'), 'run HTTP tests with meetings/requirements.txt')
class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp import WSMsgType, web
        from aiohttp.test_utils import TestClient, TestServer

        self.headers = {'Host': urlsplit(ORIGIN).netloc}
        self.signals = []

        async def sfu(request):
            self.signals.append((request.path, dict(request.query), request.headers.get('Authorization')))
            if request.path.endswith('/validate'):
                return web.Response(text='LiveKit')
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            async for message in socket:
                if message.type == WSMsgType.BINARY:
                    await socket.send_bytes(message.data[::-1])
                elif message.type == WSMsgType.TEXT:
                    await socket.send_str(message.data.upper())
            return socket

        upstream = web.Application()
        upstream.router.add_get('/rtc/v1', sfu)
        upstream.router.add_get('/rtc/v1/validate', sfu)
        backend = TestServer(upstream)
        await backend.start_server()
        self.addAsyncCleanup(backend.close)
        self.notes_reads = []

        def notes(claims):
            self.notes_reads.append(claims['sub'])
            return {'state': 'test-only'}

        # Substitute only the SFU address and transport check; exercise real HTTP and WS routes.
        with patch('meetings.web._upstream', return_value=str(backend.make_url('/')).rstrip('/')):
            self.app = create_app(state=STATE, keys=KEYS, origin=ORIGIN, notes=notes)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def headers_for(self, bearer):
        return {**self.headers, 'Authorization': f'Bearer {bearer}'}

    async def test_lan_and_insecure_requests_are_denied(self):
        response = await self.client.get('/', headers={**self.headers, 'X-Forwarded-For': STATE['ip'],
                                                       'X-Forwarded-Proto': 'https'})
        self.assertEqual(response.status, 403)
        for secure, remote, expected in ((True, STATE['ip'], True), (False, STATE['ip'], False),
                                         (True, '198.51.100.4', False), (True, '127.0.0.1', False)):
            self.assertIs(_tailnet_request(SimpleNamespace(secure=secure, remote=remote)), expected)

    async def test_host_origin_and_pinned_local_sdk(self):
        with patch('meetings.web._tailnet_request', return_value=True):
            response = await self.client.get('/', headers={'Host': 'example.com'})
            self.assertEqual(response.status, 403)
            response = await self.client.get('/', headers={**self.headers, 'Origin': 'https://example.com'})
            self.assertEqual(response.status, 403)
            response = await self.client.get('/livekit-client-2.18.5.umd.js', headers=self.headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
            self.assertEqual(hashlib.sha256(await response.read()).hexdigest(),
                             '4d3190de3ff59244a0aa11a8389f576bc49ab3908c81047ebd9113ce89fd20f2')

    async def test_websocket_and_validate_forward_only_verified_token(self):
        with patch('meetings.web._tailnet_request', return_value=True):
            response = await self.client.get('/rtc/v1/validate?access_token=bad', headers=self.headers)
            self.assertEqual(response.status, 401)
            self.assertEqual(self.signals, [])
            bearer = token('view', identity='guest-view')
            query = {'access_token': bearer, 'join_request': 'a+/='}
            path = '/rtc/v1/validate'
            response = await self.client.get(path, params=query, headers=self.headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(self.signals[0], (path, {'join_request': 'a+/='}, f'Bearer {bearer}'))
            async with self.client.ws_connect('/rtc/v1', params=query, headers=self.headers) as ws:
                await ws.send_bytes(b'abc')
                self.assertEqual((await ws.receive(timeout=2)).data, b'cba')
                await ws.send_str('abc')
                self.assertEqual((await ws.receive(timeout=2)).data, 'ABC')
            response = await self.client.get('/twirp/livekit.RoomService/ListRooms', headers=self.headers)
            self.assertEqual(response.status, 404)

    async def test_session_role_and_owner_notes_ignore_caller_role(self):
        with patch('meetings.web._tailnet_request', return_value=True):
            headers = {**self.headers_for(token('view', identity='guest-view')), 'X-Hermes-Role': 'owner'}
            response = await self.client.get('/api/session?role=owner', headers=headers)
            self.assertEqual(await response.json(), {'identity': 'guest-view', 'role': 'view', 'room': STATE['room'],
                                                     'canPublish': False, 'notes': False})
            response = await self.client.get('/api/notes', headers=headers)
            self.assertEqual(response.status, 403)
            self.assertEqual(self.notes_reads, [])
            response = await self.client.get('/api/notes', headers=self.headers_for(token('owner')))
            self.assertEqual(await response.json(), {'state': 'test-only'})
            self.assertEqual(self.notes_reads, ['kevin'])

    async def test_web_start_rejects_another_tailnet_ip_before_touching_cert(self):
        with patch('meetings.web.tailnet_ip', return_value='100.64.0.12'):
            with self.assertRaisesRegex(ValueError, 'does not match'):
                await start_web(self.app, cert_file='not-a-cert', key_file='not-a-key')
