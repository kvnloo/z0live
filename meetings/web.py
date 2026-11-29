"""Private owner gateway and separate public guest entrypoint for LiveKit Cloud."""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import signal
import ssl
import time
from collections.abc import AsyncIterator
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

from .server import Meetings, TAILNET, mint, tailnet_ip

ASSETS = Path(__file__).with_name('web_assets')
SDK = 'livekit-client-2.18.5.umd.js'
SDK_SHA256 = '4d3190de3ff59244a0aa11a8389f576bc49ab3908c81047ebd9113ce89fd20f2'
ROLES = ('owner', 'full', 'view')


def _origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not re.fullmatch(r'(?:[a-z0-9-]+\.){2,}ts\.net', parsed.hostname or '')
            or parsed.netloc != parsed.hostname + (f':{parsed.port}' if parsed.port is not None else '')
            or parsed.port == 0 or parsed.path not in ('', '/') or '?' in value or '#' in value):
        raise ValueError('expected HTTPS origin at a Tailscale DNS name')
    return 'https://' + parsed.netloc


def _upstream(state):
    ip = ipaddress.ip_address(state.get('ip', ''))
    port = state.get('port')
    if (state.get('mode') != 'tailnet' or ip not in TAILNET or type(port) is not int
            or not 1 <= port <= 65535 or state.get('url') != f'ws://{ip}:{port}'
            or not state.get('room') or not state.get('owner')):
        raise ValueError('expected local tailnet LiveKit meeting state')
    return f'http://{ip}:{port}'


def _cloud_url(state):
    url = state.get('url', '')
    if (state.get('mode') != 'cloud' or not isinstance(url, str)
            or not re.fullmatch(r'wss://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.livekit\.cloud', url)
            or not all(isinstance(state.get(k), str) and state[k].strip() for k in ('room', 'owner'))):
        raise ValueError('expected a LiveKit Cloud project URL, room and owner identity')
    return url


def _guest_origin(value):
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    m = re.fullmatch(rf'https://((?:{label}\.)+[a-z]{{2,63}})/?', value)
    if not m or m[1].endswith(('.ts.net', '.local', '.localhost', '.internal')):
        raise ValueError('expected a public HTTPS guest origin on port 443')
    return f'https://{m[1]}'


def _decode(segment):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', segment):
        raise ValueError('invalid JWT encoding')
    raw = base64.urlsafe_b64decode(segment + '=' * (-len(segment) % 4))
    if base64.urlsafe_b64encode(raw).rstrip(b'=').decode() != segment:
        raise ValueError('noncanonical JWT encoding')
    return raw


def verify_token(token, keys, state, *, now=None):
    """Return verified LiveKit claims for this room, or raise ValueError."""
    try:
        if not token or len(token) > 8192:
            raise ValueError
        header, payload, signature = token.split('.')
        expected = hmac.digest(keys['secret'].encode(), f'{header}.{payload}'.encode(), 'sha256')
        if not hmac.compare_digest(expected, _decode(signature)):
            raise ValueError
        if json.loads(_decode(header))['alg'] != 'HS256':
            raise ValueError
        claims = json.loads(_decode(payload))
        video = claims['video']
        role = claims['attributes']['hermes.role']
        identity = claims['sub']
        at = time.time() if now is None else now
        if (claims['iss'] != keys['key'] or not isinstance(identity, str) or not identity
                or type(claims['nbf']) is not int or type(claims['exp']) is not int
                or not claims['nbf'] <= at < claims['exp']
                or video['room'] != state['room'] or video['roomJoin'] is not True
                or role not in ROLES or (role == 'owner') != (identity == state['owner'])):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        raise ValueError('invalid or expired meeting token') from exc
    return claims


def issue_invite(meeting, origin, name='', role='view', ttl_minutes=120):
    """Trusted local controller only. Issue a distinct guest identity; never mint an owner link."""
    origin = _origin(origin)
    state = meeting.state()
    if not state or not meeting.owns(state, 'server_pid'):
        raise ValueError('no meeting owned by this controller')
    _upstream(state)
    return _invite(state, meeting.keys(), origin, name, role, ttl_minutes)


def issue_cloud_invite(state, keys, origin, name='', role='full', ttl_minutes=30):
    _cloud_url(state)
    return _invite(state, keys, _guest_origin(origin), name, role, ttl_minutes)


def _invite(state, keys, origin, name, role, ttl_minutes):
    if role not in ('view', 'full'):
        raise ValueError('only view/full guest links can be issued')
    if type(ttl_minutes) is not int or not 1 <= ttl_minutes <= 360:
        raise ValueError('ttl_minutes must be an integer from 1 to 360')
    if not isinstance(name, str) or len(name) > 80 or any(ord(char) < 32 for char in name):
        raise ValueError('invalid guest name')
    identity = 'guest-' + secrets.token_hex(12)
    if identity == state['owner']:
        raise ValueError('reserved owner identity')
    token = mint(keys['key'], keys['secret'], identity, state['room'], role,
                 name=name.strip() or ('Viewer' if role == 'view' else 'Guest'), ttl_s=ttl_minutes * 60)
    return {'ok': True, 'identity': identity, 'role': role, 'room': state['room'],
            'link': origin + '/#' + urlencode({'token': token}), 'expires_minutes': ttl_minutes}


def _tailnet_request(request):
    if not request.secure or not request.remote:
        return False
    try:
        return ipaddress.ip_address(request.remote) in TAILNET
    except ValueError:
        return False


@lru_cache(maxsize=1)
def _bind_key():
    from aiohttp import web

    return web.AppKey('meetings.web.bind', tuple)


def create_app(*, state, keys, origin, notes: Callable[[dict], Any] | None = None, notes_store=None,
               current_meeting=None, destinations=None, public_guest=False):
    """Build one dedicated aiohttp app. Optional notes(claims) returns owner-only JSON."""
    import aiohttp
    from aiohttp import web
    from yarl import URL

    from .notes.approvals import ApprovalConflict, Journal

    state, keys = dict(state), dict(keys)
    if public_guest and any(x is not None for x in (notes, notes_store, current_meeting, destinations)):
        raise ValueError('owner resources cannot be configured on the guest service')
    journal = Journal(notes_store) if notes_store and current_meeting and destinations else None
    origin = _guest_origin(origin) if public_guest else _origin(origin)
    host = urlsplit(origin).netloc
    cloud = _cloud_url(state) if public_guest or state.get('mode') == 'cloud' else None
    upstream = None if cloud else _upstream(state)
    # Cloud SDK discovery/failover can use regional endpoints under the Cloud domain.
    connect = 'https://*.livekit.cloud wss://*.livekit.cloud' if cloud else origin.replace('https:', 'wss:', 1)
    sdk = (ASSETS / SDK).read_bytes()
    if hashlib.sha256(sdk).hexdigest() != SDK_SHA256:
        raise ValueError('LiveKit SDK integrity mismatch')
    index = (ASSETS / 'index.html').read_bytes()
    if public_guest:
        index = index.replace(b'TAILNET ONLY', b'GUEST INVITE', 1)
    static = {
        '/': ('text/html', index),
        '/meeting.mjs': ('text/javascript', (ASSETS / 'meeting.mjs').read_bytes()),
        '/meeting.css': ('text/css', (ASSETS / 'meeting.css').read_bytes()),
        '/' + SDK: ('text/javascript', sdk),
    }
    headers = {
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; "
        f"connect-src 'self' {connect}; media-src 'self' blob:; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
        'Cache-Control': 'no-store', 'Permissions-Policy': 'camera=(self), microphone=(self), display-capture=(self)',
    }

    @web.middleware
    async def boundary(request, handler):
        if ((not public_guest and not _tailnet_request(request)) or request.headers.get('Host') != host
                or request.headers.get('Origin', origin) != origin):
            raise web.HTTPForbidden()
        return await handler(request)

    app = web.Application(middlewares=[boundary], client_max_size=4096)

    async def response_headers(_request, response):
        response.headers.update(headers)

    app.on_response_prepare.append(response_headers)

    client = web.AppKey('client', aiohttp.ClientSession)
    trace = aiohttp.TraceConfig()

    async def no_redirect(_session, _context, _params):
        # The LiveKit websocket handshake must never follow an upstream redirect.
        raise aiohttp.ClientConnectionError('unexpected upstream redirect')

    trace.on_request_redirect.append(no_redirect)

    async def resources_context(app: web.Application) -> AsyncIterator[None]:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8),
                                         cookie_jar=aiohttp.DummyCookieJar(), trace_configs=[trace]) as session:
            app[client] = session
            yield

    if upstream is not None:
        app.cleanup_ctx.append(resources_context)

    async def approval_worker(_app):
        assert journal is not None and current_meeting is not None
        stop = asyncio.Event()

        async def run():
            while not stop.is_set():
                try:
                    mid = await asyncio.to_thread(current_meeting)
                    if mid:
                        await asyncio.to_thread(journal.execute, mid, destinations)
                except (OSError, ValueError, KeyError):
                    pass
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

        task = asyncio.create_task(run())
        try:
            yield
        finally:
            stop.set()
            await task

    if journal is not None:
        app.cleanup_ctx.append(approval_worker)

    async def asset(request):
        content_type, body = static[request.path]
        return web.Response(body=body, content_type=content_type)

    def authorize(request, *, signal_token=False):
        auth = request.headers.get('Authorization', '')
        token = auth[7:] if auth.startswith('Bearer ') else ''
        if signal_token:
            params = request.query.getall('access_token', [])
            if params:
                if token or len(params) != 1:
                    raise web.HTTPUnauthorized()
                token = params[0]
        try:
            return verify_token(token, keys, state), token
        except ValueError:
            raise web.HTTPUnauthorized() from None

    async def session_info(request):
        claims, _ = authorize(request)
        role = claims['attributes']['hermes.role']
        if public_guest and role == 'owner':
            raise web.HTTPForbidden()
        result = {'room': state['room'], 'identity': claims['sub'], 'role': role,
                                  'canPublish': role != 'view' and claims['video'].get('canPublish') is True,
                                  'notes': notes is not None and role == 'owner'}
        if journal is not None and role == 'owner':
            result['approvals'] = True
        if cloud:
            result['livekitUrl'] = cloud
        return web.json_response(result)

    async def approvals(request):
        assert journal is not None and current_meeting is not None
        claims, _ = authorize(request)
        if claims['attributes']['hermes.role'] != 'owner':
            raise web.HTTPForbidden()
        mid = await asyncio.to_thread(current_meeting)
        if not mid:
            if request.method == 'GET':
                return web.json_response({'request': None})
            raise web.HTTPConflict()
        try:
            if request.method == 'GET':
                result = await asyncio.to_thread(journal.latest, mid)
            else:
                if request.content_type != 'application/json':
                    raise web.HTTPUnsupportedMediaType()
                data = await request.json()
                if request.path.endswith('/approve'):
                    if (not isinstance(data, dict) or set(data) != {'id', 'hash'}
                            or not all(isinstance(value, str) for value in data.values())):
                        raise ValueError('Invalid approval.')
                    result = await asyncio.to_thread(journal.approve, mid, data['id'], data['hash'], via='tap')
                    result['status'] = 'processing'
                else:
                    result = await asyncio.to_thread(journal.propose, mid, claims['sub'], data, destinations)
        except (ApprovalConflict, KeyError):
            raise web.HTTPConflict() from None
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None
        return web.json_response({'request': result})

    async def get_notes(request):
        if notes is None:
            raise web.HTTPNotFound()
        claims, _ = authorize(request)
        if claims['attributes']['hermes.role'] != 'owner':
            raise web.HTTPForbidden()
        return web.json_response(await asyncio.to_thread(notes, claims))

    async def archive(request):
        from .notes.web import meeting_response
        claims, _ = authorize(request)
        if claims['attributes']['hermes.role'] != 'owner':
            raise web.HTTPForbidden()
        status, headers, body = await asyncio.to_thread(
            meeting_response, notes_store, request.match_info['meeting_id'], authorize=lambda: True,
            format='json' if request.path.endswith('/record.json') else 'html')
        return web.Response(status=status, headers=dict(headers), body=body)

    async def pipe(source, target):
        async for message in source:
            if message.type == aiohttp.WSMsgType.BINARY:
                await target.send_bytes(message.data)
            elif message.type == aiohttp.WSMsgType.TEXT:
                await target.send_str(message.data)
            else:
                break

    async def signal_route(request):
        assert upstream is not None
        _, token = authorize(request, signal_token=True)
        query = [(key, val) for key, val in request.query.items() if key != 'access_token']
        url = URL(upstream + request.path).with_query(query)
        auth = {'Authorization': 'Bearer ' + token}
        session = request.app[client]
        if request.path.endswith('/validate'):
            try:
                async with session.get(url, headers=auth, allow_redirects=False) as result:
                    return web.Response(status=result.status if 400 <= result.status < 500 else
                                        (200 if result.status == 200 else 502))
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise web.HTTPBadGateway() from None
        browser = web.WebSocketResponse(autoclose=True, heartbeat=30, max_msg_size=2 * 1024 * 1024)
        if not browser.can_prepare(request).ok:
            raise web.HTTPBadRequest()
        try:
            sfu = await session.ws_connect(url, headers=auth, heartbeat=30, max_msg_size=2 * 1024 * 1024)
        except aiohttp.WSServerHandshakeError as exc:
            if exc.status in (400, 401, 403, 404, 429):
                return web.Response(status=exc.status)
            raise web.HTTPBadGateway() from None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise web.HTTPBadGateway() from None
        try:
            await browser.prepare(request)
            tasks = [asyncio.create_task(pipe(browser, sfu)), asyncio.create_task(pipe(sfu, browser))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await asyncio.gather(sfu.close(), browser.close(), return_exceptions=True)
        return browser

    for path in static:
        app.router.add_get(path, asset)
    app.router.add_get('/api/session', session_info, allow_head=False)
    if journal is not None:
        app.router.add_get('/api/approvals', approvals, allow_head=False)
        app.router.add_post('/api/approvals', approvals)
        app.router.add_post('/api/approvals/approve', approvals)
    if notes is not None:
        app.router.add_get('/api/notes', get_notes, allow_head=False)
    if notes_store is not None:
        from .notes.web import OWNER_ROUTE
        app.router.add_get(OWNER_ROUTE + '{meeting_id}', archive, allow_head=False)
        app.router.add_get(OWNER_ROUTE + '{meeting_id}/record.json', archive, allow_head=False)
    if upstream is not None:
        for path in ('/rtc', '/rtc/validate', '/rtc/v1', '/rtc/v1/validate'):
            app.router.add_get(path, signal_route, allow_head=False)
    if not public_guest:
        app[_bind_key()] = (state['ip'], urlsplit(origin).port or 443)
    return app


async def start_web(app, *, cert_file, key_file):
    """Start only on this host's Tailscale IPv4; return an AppRunner for cleanup()."""
    from aiohttp import web

    ip, port = app[_bind_key()]
    if ip != tailnet_ip():
        raise ValueError('meeting state does not match this host’s Tailscale address')
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(cert_file, key_file)

    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
    try:
        await runner.setup()
        await web.TCPSite(runner, ip, port, ssl_context=tls).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner


async def _run(args):
    meeting = Meetings(args.state_dir)
    if args.cloud_room:
        state = json.loads(Path(args.cloud_room).read_text())
        _cloud_url(state)
    else:
        state = meeting.state()
        _upstream(state)
    if args.public_guest and (not args.cloud_room or args.notes_dir or args.cert_file or args.key_file
                              or any((args.kanban_board, args.kanban_assignee, args.kanban_home,
                                      args.calendar_id, args.gws_credentials_file))):
        raise ValueError('public guest service requires Cloud and cannot configure owner resources')
    # Never generate new keys in an independent web process.
    keys = json.loads((meeting.dir / 'keys.json').read_text())
    origin = f'https://{args.hostname}'
    if args.public_guest:
        from aiohttp import web
        app = create_app(state=state, keys=keys, origin=origin, public_guest=True)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
    else:
        ip = tailnet_ip()
        if args.cloud_room:
            state = {**state, 'ip': ip, 'started': time.time()}
        if state['ip'] != ip or not args.cert_file or not args.key_file:
            raise ValueError('owner gateway requires this machine’s tailnet and TLS certificate')
        if args.port != 443:
            origin += f':{args.port}'
        runner = None
    from .notes.store import NotesStore
    store = NotesStore(args.notes_dir) if args.notes_dir else None
    configured = (args.kanban_board, args.kanban_assignee, args.calendar_id, args.gws_credentials_file)
    destinations = None
    if any(configured):
        if not store or not all(configured):
            raise ValueError('follow-ups require notes, board, assignee, calendar and gws credential file')
        from .notes.destinations import Destinations
        destinations = Destinations(board=args.kanban_board, assignee=args.kanban_assignee,
                                    calendar_id=args.calendar_id, credentials_file=args.gws_credentials_file,
                                    hermes=args.hermes_bin, gws=args.gws_bin, hermes_home=args.kanban_home)

    def current_meeting():
        try:
            status_file = meeting.dir / 'bot-status.json'
            stamp = status_file.stat().st_mtime
            status = json.loads(status_file.read_text())
            if args.cloud_room and (status.get('room') != state['room'] or status['t'] - status['uptime_s'] < state['started'] - 1):
                return None
            if stamp >= state['started'] and 0 <= time.time() - status['t'] <= 5 and status['owner'] == state['owner']:
                return status['meeting_id']
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def current_notes(_claims):
        assert store is not None
        try:
            if args.cloud_room:
                mid = current_meeting()
                return store.record(mid) if mid else {'transcript': [], 'notes': [], 'action_items': []}
            status = json.loads((meeting.dir / 'bot-status.json').read_text())
            return store.record(status['meeting_id'])
        except (OSError, ValueError, KeyError):
            return {'transcript': [], 'notes': [], 'action_items': []}

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    if runner is None:
        app = create_app(state=state, keys=keys, origin=origin, notes=current_notes if store else None,
                         notes_store=store, current_meeting=current_meeting, destinations=destinations)
        runner = await start_web(app, cert_file=args.cert_file, key_file=args.key_file)
    try:
        if args.public_guest:
            from aiohttp import web
            await runner.setup()
            await web.TCPSite(runner, '127.0.0.1', args.port).start()
        print(f'Meeting HTTPS listening at {origin}', flush=True)
        await stop.wait()
    finally:
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', required=True)
    parser.add_argument('--hostname', required=True)
    parser.add_argument('--port', type=int, default=9443)
    parser.add_argument('--cert-file')
    parser.add_argument('--key-file')
    parser.add_argument('--cloud-room', help='Trusted JSON with mode=cloud, url, room and owner')
    parser.add_argument('--public-guest', action='store_true', help='Serve guests on loopback behind an HTTPS proxy')
    parser.add_argument('--issue-guest', choices=('full', 'view'), help='Print a private Cloud invite; do not start a server')
    parser.add_argument('--guest-name', default='')
    parser.add_argument('--ttl-minutes', type=int, default=30)
    parser.add_argument('--notes-dir')
    parser.add_argument('--kanban-board')
    parser.add_argument('--kanban-assignee')
    parser.add_argument('--kanban-home')
    parser.add_argument('--calendar-id')
    parser.add_argument('--gws-credentials-file')
    parser.add_argument('--gws-bin', default='gws')
    parser.add_argument('--hermes-bin', default='hermes')
    args = parser.parse_args()
    if args.issue_guest:
        if not args.cloud_room or args.public_guest:
            parser.error('--issue-guest requires --cloud-room and no server mode')
        state = json.loads(Path(args.cloud_room).read_text())
        keys = json.loads((Meetings(args.state_dir).dir / 'keys.json').read_text())
        print(issue_cloud_invite(state, keys, f'https://{args.hostname}', args.guest_name,
                                 args.issue_guest, args.ttl_minutes)['link'])
    else:
        asyncio.run(_run(args))


if __name__ == '__main__':
    main()
