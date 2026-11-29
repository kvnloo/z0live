"""Synthetic LiveKit room, real Hermes API test board, recorded Calendar mock."""
import argparse
import asyncio
import base64
from contextlib import AsyncExitStack
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from aiohttp import ClientSession
from .notes.destinations import Destinations
from .notes.approvals import Journal
from .notes.store import NotesStore
from .selftest_web import CDP, port, until
from .server import Meetings, stop_process, tailnet_ip
from .web import create_app, start_web


class FixtureProviders:
    def __init__(self, root):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        self.kb, self.connect = kb, connect_closing
        self.path = root / 'hermes-kanban-test.db'
        self.kb.init_db(self.path)
        self.ids, self.events, self.calls = [], {}, []

    def __call__(self, argv, *, env, stdin, timeout):
        if argv[0] == 'hermes':
            assert argv[1:4] == ['kanban', '--board', 'meeting-test']
            with self.connect(self.path) as db:
                if argv[4] == 'create':
                    assert '--triage' in argv and '--body-file' in argv
                    cid = self.kb.create_task(db, title=argv[-1], body=stdin, workspace_kind='scratch',
                                              assignee='owner', triage=True, board='meeting-test',
                                              idempotency_key=argv[argv.index('--idempotency-key') + 1])
                    self.ids.append(cid)
                else:
                    assert argv[4] == 'show'
                    cid = argv[-1]
                row = asdict(self.kb.get_task(db, cid))
            return 0, json.dumps({'task': row} if argv[4] == 'show' else row)
        assert argv[:3] == ['gws', 'calendar', 'events']
        params = json.loads(argv[argv.index('--params') + 1])
        assert params['calendarId'] == 'fixture-calendar'
        if argv[3] == 'insert':
            assert params['sendUpdates'] == 'none'
            event = json.loads(argv[argv.index('--json') + 1])
            self.events[event['id']] = event
            self.calls.append({'method': 'insert', 'params': params, 'body': event})
        else:
            assert argv[3] == 'get'
            event = self.events[params['eventId']]
            self.calls.append({'method': 'get', 'params': params})
        return 0, json.dumps(event)

    def cleanup(self):
        with self.connect(self.path) as db:
            for cid in self.ids:
                assert self.kb.archive_task(db, cid)
                assert self.kb.get_task(db, cid).status == 'archived'
                print('Archived disposable card', cid, flush=True)
        for eid in list(self.events):
            self.events.pop(eid)
            print('Removed mocked event', eid, flush=True)


async def run(a):
    root = Path(a.run).absolute()
    root.mkdir(mode=0o700)
    sys.path.append(a.hermes_source)
    providers = FixtureProviders(root)
    async with AsyncExitStack() as stack:
        stack.callback(providers.cleanup)
        ip = tailnet_ip()
        web_port = port(ip, socket.SOCK_STREAM)
        hostname = 'fixture.meeting.example.ts.net'
        origin = f'https://{hostname}:{web_port}'
        cert, key = root / 'cert.pem', root / 'key.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', f'/CN={hostname}', '-keyout', str(key), '-out', str(cert)],
                       check=True, capture_output=True)
        pub = subprocess.check_output(['openssl', 'x509', '-in', cert, '-pubkey', '-noout'])
        der = subprocess.check_output(['openssl', 'pkey', '-pubin', '-outform', 'DER'], input=pub)
        pin = base64.b64encode(hashlib.sha256(der).digest()).decode()
        store = NotesStore(root / 'notes')
        mid = store.create()
        for i, (speaker, text) in enumerate([('owner', 'I will review the delivery report'),
                                             ('owner', 'I will prepare the launch checklist'),
                                             ('guest-fixture', 'Action (owner): Exclude guest suggestion')]):
            store.append(mid, speaker=speaker, text=text, start_ms=i, end_ms=i+1)
        m = Meetings(root / 'room', bot_python=sys.executable)
        m.start('tailnet', f'launch-review-{uuid4().hex[:6]}', port(ip, socket.SOCK_STREAM),
                port(ip, socket.SOCK_DGRAM), owner='owner',
                bot_args=['--voice-url', '', '--asr-url', 'http://127.0.0.1:1', '--notes-dir', str(store.root),
                          '--meeting-id', mid])
        stack.callback(m.leave)
        dest = Destinations(board='meeting-test', assignee='owner', calendar_id='fixture-calendar',
                            credentials_file=root / 'unused-mock-credentials', runner=providers)
        app = create_app(state=m.state(), keys=m.keys(), origin=origin, notes_store=store,
                         notes=lambda _: store.record(mid), current_meeting=lambda: mid, destinations=dest)
        web_runner = await start_web(app, cert_file=cert, key_file=key)
        stack.push_async_callback(web_runner.cleanup)
        owner = m.invite(role='owner')['token']
        guest = m.invite(identity='fixture', role='full')['token']
        async with ClientSession() as http:
            challenge = {'id': '0' * 32, 'hash': '0' * 64}
            guest_headers = {'Authorization': 'Bearer ' + guest, 'X-Hermes-Role': 'owner'}
            for method, path, body in [('GET', '/api/approvals', None),
                                       ('POST', '/api/approvals', {}),
                                       ('POST', '/api/approvals/approve', challenge)]:
                async with http.request(method, f'https://{ip}:{web_port}' + path, ssl=False,
                                        headers=guest_headers | {'Host': urlsplit(origin).netloc}, json=body) as res:
                    assert res.status == 403, (method, path, res.status)
                    print(method, path, 'guest → 403', flush=True)
            assert not providers.ids and not providers.events
            with (root / 'chrome.log').open('wb') as log:
                flags = ['--no-sandbox'] if a.outer_sandbox else []
                chrome = subprocess.Popen([a.chrome, '--headless=new', '--no-first-run', '--disable-gpu',
                                           '--disable-background-networking', '--no-proxy-server',
                                           '--remote-debugging-port=0', f'--host-resolver-rules=MAP {hostname} {ip}',
                                           '--ignore-certificate-errors-spki-list=' + pin,
                                           '--user-data-dir=' + str(root / 'chrome'), *flags, 'about:blank'],
                                          stdout=log, stderr=log)
                stack.callback(stop_process, chrome)
                devtools = root / 'chrome/DevToolsActivePort'
                await until(devtools.is_file, timeout=12)
                control = 'http://127.0.0.1:' + devtools.read_text().splitlines()[0]
                async with http.get(control + '/json/list') as res:
                    page_info = next(x for x in await res.json() if x['type'] == 'page')
                async with http.ws_connect(page_info['webSocketDebuggerUrl'], max_msg_size=12 * 1024**2) as ws:
                    page = CDP(ws)
                    await page.call('Page.enable')
                    await page.call('Emulation.setDeviceMetricsOverride', width=1180, height=1100,
                                    mobile=False, deviceScaleFactor=2)
                    await page.call('Page.navigate', url=origin)
                    await page.until("document.querySelector('#join')?.disabled === false")
                    await page.eval(f"document.querySelector('#token').value={json.dumps(owner)}; document.querySelector('#join').click()")
                    await page.until("document.querySelector('#status').textContent.endsWith(' · owner')")
                    assert await page.eval('devicePixelRatio') == 2
                    await page.eval("""for (const [id,value] of Object.entries({'ap-summary':'Launch review',
                    'ap-date':'2090-01-01','ap-time':'12:00','ap-zone':'UTC'})) document.getElementById(id).value=value;
                    document.getElementById('ap-prepare').click()""")
                    await page.until("!!document.querySelector('#approval-view button')")
                    pending = Journal(store).latest(mid)
                    assert pending and pending['status'] == 'pending'
                    exact = {field: pending[field] for field in ('id', 'hash')}
                    async with http.post(f'https://{ip}:{web_port}/api/approvals/approve', ssl=False,
                                         headers=guest_headers | {'Host': urlsplit(origin).netloc}, json=exact) as res:
                        assert res.status == 403
                        print('Guest with exact request id/hash → 403', flush=True)
                    assert not providers.ids and not providers.events
                    async def shot(name):
                        result = await page.call('Page.captureScreenshot', format='png', fromSurface=True)
                        (root / (name + '.png')).write_bytes(base64.b64decode(result['data']))
                    await shot('owner-approval-dpr2')
                    await page.eval("document.querySelector('#approval-view button').click()")
                    await page.until("!!document.querySelector('#approval-view .status-done')")
                    await shot('owner-receipt-dpr2')
                    await page.eval("document.querySelector('#leave').click()")
        req = store.record(mid)['approvals'][0]
        assert req['status'] == 'done' and req['via'] == 'tap'
        assert len(providers.ids) == 2 and req['receipt']['cards'] == providers.ids
        assert list(providers.events) == [req['receipt']['event']]
        print('Verified receipt', json.dumps(req['receipt']), flush=True)
        print('Recorded Calendar request shape', json.dumps(providers.calls), flush=True)
    print('Fixture teardown complete', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True)
    parser.add_argument('--chrome', required=True)
    parser.add_argument('--hermes-source', required=True)
    parser.add_argument('--outer-sandbox', action='store_true',
                        help='use only under an existing OS sandbox, with the disposable fixture profile')
    asyncio.run(run(parser.parse_args()))
