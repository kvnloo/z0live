"""Account-pinned Claude subscription connector for /v1/ask-pinned.

The `claude` CLI owns the subscription login (keychain or config dir); this module never reads it
from disk. Each call runs the CLI against a one-shot loopback relay. The relay holds the CLI's single
Messages request and, with those exact Authorization bytes, asks Anthropic's identity endpoint
(no inference) which organization the credential belongs to. Only an exact match with the enrolled
organization is forwarded, once. The receipt is read from the native response: the
`anthropic-organization-id` header, the `message_start` model and id, and the stream's usage. The CLI's
own output is ignored. A config directory, ledger label or requested model is never treated as proof.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from pinned_lane import Binding, Final, Refusal, Route, Session, count, identity, Usage

PROVIDER = 'claude-subscription-directsdk-experimental'
UPSTREAM = 'https://api.anthropic.com'
PROFILE_PATH = '/api/oauth/profile'
ORG_HEADER = 'anthropic-organization-id'
# Native auth/backend overrides would make the CLI bypass or re-point the subscription login.
STRIPPED_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_FOUNDRY_API_KEY',
                'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
                'CLAUDE_CODE_EXTRA_BODY', 'CLAUDE_CODE_EFFORT_LEVEL')
DEFAULT_ENV = None  # None: inherit os.environ at call time.


class EnrollmentError(Exception):
    pass


class _Capture:
    """One native Messages SSE stream, decoded only from what the provider sent."""

    def __init__(self):
        self.buffer = b''
        self.message = None
        self.text = []
        self.delta_usage = {}
        self.stop_reason = None
        self.stopped = False

    def feed(self, chunk):
        self.buffer += chunk
        while b'\n\n' in self.buffer:
            raw, self.buffer = self.buffer.split(b'\n\n', 1)
            data = b''.join(line[5:].strip() for line in raw.split(b'\n') if line.startswith(b'data:'))
            if data:
                try:
                    self.event(json.loads(data))
                except (ValueError, TypeError, AttributeError):
                    pass

    def event(self, event):
        kind = event.get('type')
        if kind == 'message_start' and isinstance(event.get('message'), dict):
            self.message = event['message']
        elif kind == 'content_block_delta' and event.get('delta', {}).get('type') == 'text_delta':
            self.text.append(event['delta'].get('text', ''))
        elif kind == 'message_delta':
            self.stop_reason = (event.get('delta') or {}).get('stop_reason')
            self.delta_usage = event.get('usage') if isinstance(event.get('usage'), dict) else {}
        elif kind == 'message_stop':
            self.stopped = True


class _Relay:
    """Loopback endpoint for exactly one CLI Messages request."""

    def __init__(self, upstream, principal, route, user, deadline, forward=True):
        self.upstream, self.principal, self.route, self.user = urlsplit(upstream), principal, route, user
        self.deadline, self.forward = deadline, forward
        self.lock = threading.Lock()
        self.used = False
        self.denied = 0
        self.refusal = None  # (status, code) when the request was refused before inference
        self.profile = None
        self.status = self.request_id = self.org = None
        self.capture = _Capture()
        self.done = threading.Event()
        self.prefix = '/pin/' + secrets.token_urlsafe(24)
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass  # Authorization and prompts never enter logs.

            def answer(self, status, message):
                data = json.dumps({'type': 'error', 'error': {'type': 'invalid_request_error', 'message': message}}).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.answer(404, 'not found')

            def do_POST(self):
                relay.handle(self)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}{self.prefix}'
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        self.thread.start()

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def connect(self):
        target = self.upstream
        if target.scheme == 'https':
            return HTTPSConnection(target.hostname, target.port, timeout=self.remaining(),
                                   context=ssl.create_default_context())
        if target.scheme == 'http' and target.hostname in ('127.0.0.1', 'localhost'):
            return HTTPConnection(target.hostname, target.port, timeout=self.remaining())
        raise ValueError('upstream must be HTTPS or a loopback fixture')

    def identify(self, authorization):
        """Provider-side identity of this exact credential. No inference."""
        conn = self.connect()
        try:
            conn.request('GET', self.upstream.path.rstrip('/') + PROFILE_PATH,
                         headers={'Authorization': authorization, 'anthropic-beta': 'oauth-2025-04-20',
                                  'Accept': 'application/json'})
            with conn.getresponse() as response:
                if response.status != 200:
                    return None
                profile = json.loads(response.read(65536))
        finally:
            conn.close()
        org = identity((profile.get('organization') or {}).get('uuid'))
        account = profile.get('account') or {}
        # Field names observed on the real endpoint (Claude Code 2.1.328, 2026-11-29): account.email.
        return {'org': org, 'account': identity(account.get('uuid')), 'email': identity(account.get('email'))}

    def expected(self, body):
        if not isinstance(body, dict) or body.get('model') != self.route.model:
            return False
        # Claude Code 2.1.328 sends the user turn followed by its own trailing `system` message. Accept
        # exactly one user turn carrying this prompt; anything else (assistant turns, a second user turn,
        # a side request such as a quota probe) is not this call.
        messages = body.get('messages') or []
        if not all(isinstance(m, dict) and m.get('role') in ('user', 'system') for m in messages):
            return False
        users = [m for m in messages if m['role'] == 'user']
        if len(users) != 1:
            return False
        content = users[0].get('content')
        texts = [content] if isinstance(content, str) else [
            b.get('text', '') for b in content or [] if isinstance(b, dict) and b.get('type') == 'text']
        return bool(self.user) and any(self.user in t for t in texts)

    def handle(self, h):
        path = urlsplit(h.path).path
        with self.lock:
            if path != self.prefix + '/v1/messages' or self.used:
                self.denied += 1
                return h.answer(400, 'PINNED_ADMISSION_CONSUMED')
            self.used = True
        try:
            body = h.rfile.read(int(h.headers.get('Content-Length') or 0))
            authorization = h.headers.get('Authorization') or ''
            if not authorization.startswith('Bearer ') or h.headers.get('x-api-key'):
                self.refusal = (403, 'credential_unattestable')
                return h.answer(403, 'PINNED_CREDENTIAL_UNATTESTABLE')
            if self.forward and not self.expected(json.loads(body)):
                self.refusal = (502, 'unexpected_native_request')
                return h.answer(400, 'PINNED_UNEXPECTED_REQUEST')
            self.profile = self.identify(authorization)
            if not self.forward:
                return h.answer(400, 'PINNED_IDENTITY_ONLY')
            if not self.profile or not self.profile['org'] or self.profile['org'] != self.principal:
                self.refusal = (403, 'credential_mismatch')
                return h.answer(403, 'PINNED_CREDENTIAL_MISMATCH')
            headers = {k: v for k, v in h.headers.items() if k.lower() not in (
                'host', 'connection', 'content-length', 'transfer-encoding', 'accept-encoding')}
            headers['Accept-Encoding'] = 'identity'
            conn = self.connect()
            try:
                # The same Authorization bytes that were just identified; one send, no retry.
                conn.request('POST', self.upstream.path.rstrip('/') + '/v1/messages', body, headers)
                response = conn.getresponse()
                del headers, authorization
                self.status = response.status
                self.request_id = identity(response.getheader('request-id'))
                self.org = identity(response.getheader(ORG_HEADER))
                h.send_response(response.status)
                h.send_header('Content-Type', response.getheader('Content-Type') or 'application/octet-stream')
                h.send_header('Connection', 'close')
                h.end_headers()
                while True:
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    if response.status == 200:
                        self.capture.feed(chunk)
                    try:
                        h.wfile.write(chunk)
                    except OSError:
                        pass  # The CLI's copy is a courtesy; the receipt comes from the capture.
            finally:
                conn.close()
        except (TimeoutError, socket.timeout):
            self.refusal = self.refusal or (504, 'provider_timeout')
        except Exception:  # noqa: BLE001 - a relay failure is a non-answer; never leak its text.
            self.refusal = self.refusal or (502, 'pinned_transport_error')
        finally:
            self.done.set()
            h.close_connection = True

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _env(base, config_dir, relay_url, max_tokens):
    env = dict(os.environ if base is None else base)
    for key in STRIPPED_ENV:
        env.pop(key, None)
    # Claude Code keys its macOS keychain login on an explicit CLAUDE_CONFIG_DIR, so the default
    # login is selected by leaving it unset. Which login answers is proved by the relay, not by this.
    if config_dir and Path(config_dir).expanduser() != Path('~/.claude').expanduser():
        env['CLAUDE_CONFIG_DIR'] = str(Path(config_dir).expanduser())
    elif config_dir:
        env.pop('CLAUDE_CONFIG_DIR', None)
    env.update(ANTHROPIC_BASE_URL=relay_url, CLAUDE_CODE_MAX_RETRIES='0', DISABLE_AUTO_COMPACT='1',
               CLAUDE_CODE_DISABLE_AUTO_MEMORY='1', CLAUDE_CODE_DISABLE_CLAUDE_MDS='1',
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', DISABLE_TELEMETRY='1', ENABLE_TOOL_SEARCH='false',
               CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(max_tokens),
               # Adaptive thinking spent the whole 64-token budget on 2/10 real Haiku probes and
               # returned no text; a lane wants the answer, not reasoning.
               CLAUDE_CODE_DISABLE_THINKING='1')
    env.setdefault('USER', os.environ.get('USER', ''))
    return env


def _run_cli(command, env, model, system, user, relay, timeout):
    with tempfile.TemporaryDirectory(prefix='z0live-pinned-') as tmp:
        system_file = Path(tmp) / 'system.md'
        system_file.write_text(system or ' ', encoding='utf-8')
        argv = list(command) + ['-p', '--model', model, '--input-format', 'stream-json', '--output-format',
                                'stream-json', '--verbose', '--tools', '', '--system-prompt-file', str(system_file),
                                '--setting-sources', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                                '--disable-slash-commands', '--max-turns', '1', '--permission-mode', 'dontAsk',
                                '--no-session-persistence']
        frame = {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': user}]}}
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   cwd=tmp, env=env, start_new_session=True)
        try:
            process.stdin.write((json.dumps(frame) + '\n').encode())
            process.stdin.close()
            # Return as soon as the relay holds a complete native answer or a refusal; waiting
            # for the CLI to print and exit is not part of the provider's latency.
            while not relay.done.wait(.01):
                if process.poll() is not None and not relay.used:
                    raise RuntimeError('cli_exited_without_request')
                if time.monotonic() >= relay.deadline:
                    raise TimeoutError
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            process.wait(timeout=5)


def _final(relay):
    if relay.refusal:
        status, code = relay.refusal
        if code == 'provider_timeout':
            raise TimeoutError
        raise Refusal(status, code)
    if relay.status != 200:
        raise RuntimeError('upstream_http_status')
    capture = relay.capture
    if not capture.stopped or capture.message is None:
        raise Refusal(502, 'unusable_reply')
    start_usage = capture.message.get('usage') if isinstance(capture.message.get('usage'), dict) else {}
    usage = Usage(count(start_usage, 'input_tokens'), count(capture.delta_usage, 'output_tokens'),
                  count(start_usage, 'cache_read_input_tokens'), count(start_usage, 'cache_creation_input_tokens'),
                  False)
    return Final(PROVIDER, identity(capture.message.get('model')), relay.org, usage, ''.join(capture.text),
                 relay.request_id, capture.stop_reason in ('end_turn', 'stop_sequence'))


@dataclass(frozen=True)
class ClaudeConnector:
    route: Route
    principal: str
    command: tuple = ('claude',)
    upstream: str = UPSTREAM
    config_dir: str | None = None
    env: dict | None = None

    def prepare(self, timeout):
        # Identity is proved per call inside the relay, on the credential the CLI actually sends,
        # so there is no separate credential to drift between preflight and inference.
        return Session(PROVIDER, self.principal, self.complete)

    def complete(self, *, model, messages, max_tokens, timeout):
        if model != self.route.model:
            raise Refusal(403, 'route_not_pinned')
        system = ''.join(m['content'] for m in messages if m['role'] == 'system')
        user = messages[-1]['content']
        deadline = time.monotonic() + timeout
        relay = _Relay(self.upstream, self.principal, self.route, user, deadline)
        try:
            _run_cli(self.command, _env(self.env, self.config_dir, relay.url, max_tokens), model, system, user,
                     relay, timeout)
            return _final(relay)
        finally:
            relay.close()


@dataclass(frozen=True)
class Enrollment:
    binding: Binding
    account: str | None
    connector: ClaudeConnector

    def bind(self, route):
        """The same enrolled seat on another model of the same provider and ledger account."""
        if (route.provider, route.account) != (self.connector.route.provider, self.connector.route.account):
            raise EnrollmentError('route_outside_enrollment')
        return _binding(replace(self.connector, route=route))


def _binding(connector):
    return Binding(connector.principal, connector.prepare)


def rebind(binding, **changes):
    """Same enrolled principal, different CLI settings (tests: another login on the same route)."""
    connector = binding.prepare.__self__
    return _binding(replace(connector, **changes))


def enroll_claude(route, ledger_email, *, command=('claude',), upstream=UPSTREAM, config_dir=None, env=DEFAULT_ENV,
                  timeout=20):
    """Bind `route` to the organization of the login the CLI really uses, with no inference.

    The CLI's Messages request is held, its credential identified, then refused. The provider's
    account email must equal the routing ledger's email for `route.account` (passed in by the
    caller from the ledger, never from POST data).
    """
    if route.provider != PROVIDER:
        raise EnrollmentError('wrong_provider')
    deadline = time.monotonic() + timeout
    relay = _Relay(upstream, None, route, '', deadline, forward=False)
    try:
        _run_cli(command, _env(env, config_dir, relay.url, 1), route.model, '', 'identity only', relay, timeout)
    finally:
        relay.close()
    if relay.refusal:
        raise EnrollmentError(relay.refusal[1])
    profile = relay.profile
    if not profile or not profile['org'] or not profile['email']:
        raise EnrollmentError('identity_unavailable')
    if profile['email'].casefold() != str(ledger_email or '').strip().casefold():
        raise EnrollmentError('ledger_account_mismatch')
    connector = ClaudeConnector(route, profile['org'], tuple(command), upstream, config_dir, env)
    return Enrollment(_binding(connector), profile['account'], connector)
