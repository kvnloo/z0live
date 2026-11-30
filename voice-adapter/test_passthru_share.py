import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
import passthru
from share_tv import ShareTV

TOKEN = 'synthetic-tv-token'
CAP = '/share/' + 'c' * 43


class Trace:
    path = Path('2099-01-01/010000-fixture.jsonl')

    def __init__(self):
        self.rows = []

    def __call__(self, event, **data):
        self.rows.append((event, data))


class ShareTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events, self.leases = [], {}
        self.ready = True
        self.epoch = 0
        self.spawned = asyncio.Event()
        self.stop_reading = asyncio.Event()
        self.ack = asyncio.Event()
        self.ack.set()
        self.lines = asyncio.Queue()
        app = web.Application()
        app.router.add_route('*', '/api/share/{verb}', self.tv_api)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = runner.addresses[0][1]
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        token = Path(self.temp.name) / 'token'
        token.write_text(TOKEN)
        self.call = SimpleNamespace(id='voice-call', closed=False, trace=Trace(), spawn=asyncio.create_task)
        self.p = self.call.passthru = passthru.Passthru(self.call)
        self.p.tv = ShareTV(port, token)
        patcher = patch.object(asyncio, 'create_subprocess_exec', self.spawn)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addAsyncCleanup(self.p.stop, 'fixture_end')

    async def tv_api(self, request):
        if request.headers.get('Authorization') != 'Bearer ' + TOKEN:
            return web.Response(status=401)
        verb = request.match_info['verb']
        if verb == 'ready':
            self.events.append('ready' if self.ready else 'not_ready')
            return web.json_response(dict(epoch=int(request.query['epoch']), ready=self.ready))
        body = await request.json()
        key = body['key']
        self.events.append((verb, key))
        self.epoch += 1
        if verb == 'hold':
            self.leases[key] = body['source']
        if verb == 'surface':
            self.leases[key] = 'canvas'
            return web.json_response(dict(epoch=self.epoch, url=CAP))
        if verb in ('release', 'close'):
            self.leases.pop(key, None)
        return web.json_response(dict(epoch=self.epoch))

    async def spawn(self, _node, _script, config, **kwargs):
        self.events.append('spawn')
        self.cfg = json.loads(config)
        self.spawned.set()
        done = asyncio.Event()
        async def wait():
            await done.wait()
            return proc.returncode
        def exit_leg():
            proc.returncode = 0
            self.events.append('exit')
            self.lines.put_nowait(b'')
            done.set()
        def write(raw):
            cmd = json.loads(raw)
            self.events.append(cmd)
            if cmd['cmd'] == 'leave':
                exit_leg()
            elif cmd['cmd'] == 'unshare':
                async def reply():
                    await self.ack.wait()
                    self.events.append('unshare_ack')
                    self.lines.put_nowait(b'{"ev":"share.stopped"}\n')
                asyncio.create_task(reply())
        proc = SimpleNamespace(pid=123, returncode=None, wait=wait, kill=exit_leg,
                               stdout=SimpleNamespace(readline=self.lines.get),
                               stdin=SimpleNamespace(write=write, drain=AsyncMock()))
        self.exit_leg = exit_leg
        return proc

    async def start(self, **kwargs):
        return await self.p.start('http://127.0.0.1/room', 'ws://127.0.0.1/ws', **kwargs)

    async def test_room_and_canvas_order_and_unshare_ack(self):
        self.assertTrue(await self.start(share='http://127.0.0.1/mirror'))
        self.assertEqual(self.events, [('hold', 'voice-call'), 'ready', 'spawn'])
        self.assertEqual(self.cfg['share'], 'http://127.0.0.1/mirror')
        line = await passthru.execute(self.call, 'share', 'canvas')
        self.assertIn('Sharing the canvas', line)
        url = 'http://127.0.0.1:' + str(self.p.tv.port) + CAP
        self.assertEqual(self.events[3:], [('hold', 'voice-call'), 'ready',
                         ('surface', 'canvas:2099-01-01/010000'), {'cmd': 'share', 'url': url, 'canvas': True}])
        self.assertNotIn(TOKEN, url)
        self.assertNotIn(CAP, json.dumps(self.call.trace.rows))
        self.ack.clear()
        stopped = asyncio.create_task(self.p.unshare())
        await asyncio.sleep(0)
        self.assertEqual(self.events[-1], {'cmd': 'unshare'})
        self.assertEqual(set(self.leases.values()), {'room', 'canvas'})
        self.ack.set()
        await stopped
        self.assertEqual(self.events[-3:], ['unshare_ack', ('release', 'voice-call'),
                                             ('release', 'canvas:2099-01-01/010000')])
        self.assertFalse(self.leases)
        self.assertTrue(all(type(row['epoch']) is int for event, row in self.call.trace.rows
                            if event in {'passthru.share.held', 'passthru.share.released'}))

    async def test_join_and_share_timeout_refuse_without_effect(self):
        self.ready = False
        begin = asyncio.get_running_loop().time()
        line = await passthru.execute(self.call, 'join', 'http://127.0.0.1/room')
        self.assertGreaterEqual(asyncio.get_running_loop().time() - begin, 1.9)
        self.assertEqual(line, "I couldn't make the screen safe to share")
        self.assertFalse(self.spawned.is_set())
        self.assertFalse(self.leases)
        self.ready = True
        await self.start()
        self.ready = False
        line = await passthru.execute(self.call, 'share', 'canvas')
        self.assertEqual(line, "I couldn't make the screen safe to share")
        self.assertNotIn('surface', [e[0] for e in self.events if isinstance(e, tuple)])
        self.assertFalse(any(isinstance(e, dict) for e in self.events))
        self.assertEqual(self.leases, {'voice-call': 'room'})
        self.assertEqual([d['why'] for e, d in self.call.trace.rows if e == 'passthru.refused'],
                         ['share_not_ready', 'share_not_ready'])

    async def test_exit_and_teardown_release(self):
        await self.start()
        await self.p.share('', 'canvas')
        self.exit_leg()
        async with asyncio.timeout(2):
            while self.leases:
                await asyncio.sleep(.01)
        self.assertIn(('release', 'voice-call'), self.events)
        self.assertIn(('release', 'canvas:2099-01-01/010000'), self.events)
        await self.start()
        await self.p.share('', 'canvas')
        self.call.closed = True
        await self.p.stop('call_closed', close=True)
        self.assertEqual(self.events[-3:], ['exit', ('release', 'voice-call'),
                                           ('close', 'canvas:2099-01-01/010000')])
        self.assertFalse(self.leases)

    async def test_phone_uses_room_lease_before_starting_mirror(self):
        await self.start()
        self.events.clear()
        mirror = SimpleNamespace(start=lambda: self.events.append('mirror'), stop=AsyncMock())
        with patch.object(passthru, 'phone_serial', return_value='fixture'), patch.object(passthru, 'PhoneMirror', return_value=mirror):
            await passthru.execute(self.call, 'share', 'phone')
        self.assertEqual(self.events[:3], [('hold', 'voice-call'), 'ready', 'mirror'])
        self.assertEqual(self.events[3]['cmd'], 'share')
        self.assertEqual(self.leases, {'voice-call': 'room'})
