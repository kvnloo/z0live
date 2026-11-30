"""Account-pinned ChatGPT/Codex connector for /v1/ask-pinned.

Each call reads ONE access token (no pool, no refresh, no fallback), asks the Codex backend's own quota
endpoint (`/wham/usage`, no inference) which account that exact token is, refuses unless it is the
enrolled account with quota allowed, and only then sends one streamed Responses request with the same
token bytes. The receipt is the native terminal Responses event (model, id, usage). The account comes
from the provider's answer for that token, never from a config path, JWT claim, ledger label or request.
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit

from pinned_lane import Binding, Refusal, Session, codex_final, identity

PROVIDER = 'openai-codex'
BACKEND = 'https://chatgpt.com/backend-api'
USAGE_PATH = '/wham/usage'
RESPONSES_PATH = '/codex/responses'
TERMINAL = ('response.completed', 'response.incomplete', 'response.failed')


class EnrollmentError(Exception):
    pass


def sha12(value):
    return hashlib.sha256(value.encode()).hexdigest()[:12] if value else None


def auth_json_token(path='~/.codex/auth.json'):
    """The singleton Codex CLI login's current access token, read once. Not proof of anything."""
    def read():
        tokens = json.loads(Path(path).expanduser().read_text()).get('tokens') or {}
        token = tokens.get('access_token')
        if not isinstance(token, str) or not token.strip():
            raise Refusal(503, 'credential_unavailable')
        return token
    return read


def _connect(base, timeout):
    url = urlsplit(base)
    if url.scheme == 'https':
        return HTTPSConnection(url.hostname, url.port, timeout=timeout, context=ssl.create_default_context())
    if url.scheme == 'http' and url.hostname in ('127.0.0.1', 'localhost'):
        return HTTPConnection(url.hostname, url.port, timeout=timeout)
    raise ValueError('backend must be HTTPS or a loopback fixture')


def _headers(token, account):
    headers = {'Authorization': 'Bearer ' + token, 'User-Agent': 'z0live-pinned-lane', 'originator': 'z0live'}
    if account:
        headers['ChatGPT-Account-ID'] = account
    return headers


def jwt_account_hint(token):
    """The workspace the token CLAIMS. Only a request hint: the backend answers with the account the token
    really has (observed 2026-11-29: a fictional hint still returns the real account_id; no hint -> null)."""
    try:
        part = token.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
        return identity((claims.get('https://api.openai.com/auth') or {}).get('chatgpt_account_id'))
    except Exception:  # noqa: BLE001
        return None


def identify(base, token, account_hint, timeout):
    """Provider-side identity and quota of this exact token. No inference."""
    conn = _connect(base, timeout)
    try:
        conn.request('GET', urlsplit(base).path.rstrip('/') + USAGE_PATH,
                     headers=dict(_headers(token, account_hint), Accept='application/json'))
        with conn.getresponse() as response:
            if response.status != 200:
                return None
            body = json.loads(response.read(262144))
    finally:
        conn.close()
    limits = body.get('rate_limit') if isinstance(body.get('rate_limit'), dict) else {}
    return {'account': identity(body.get('account_id')), 'email': identity(body.get('email')),
            'allowed': limits.get('allowed') is True and limits.get('limit_reached') is False}


def _final_event(response):
    """The terminal native Responses event from an SSE stream, or None."""
    buffer = b''
    while True:
        chunk = response.read1(65536)
        if not chunk:
            return None
        buffer += chunk
        while b'\n\n' in buffer:
            raw, buffer = buffer.split(b'\n\n', 1)
            data = b''.join(line[5:].strip() for line in raw.split(b'\n') if line.startswith(b'data:'))
            try:
                event = json.loads(data) if data else None
            except ValueError:
                continue
            if isinstance(event, dict) and event.get('type') in TERMINAL and isinstance(event.get('response'), dict):
                return event


@dataclass(frozen=True)
class CodexConnector:
    principal: str  # Provider account_id proved at enrollment.
    token_source: Callable[[], str] | None = None
    backend: str = BACKEND
    reasoning_effort: str | None = 'low'

    def prepare(self, timeout):
        token = (self.token_source or auth_json_token())()
        try:
            seen = identify(self.backend, token, self.principal, timeout)
        except (TimeoutError, socket.timeout):
            raise
        except Exception:  # noqa: BLE001 - never echo provider text
            raise Refusal(502, 'identity_unavailable') from None
        if not seen or not seen['account']:
            raise Refusal(502, 'identity_unavailable')
        if seen['account'] != self.principal:
            raise Refusal(403, 'credential_mismatch')
        if not seen['allowed']:
            raise Refusal(429, 'provider_quota_exhausted')
        # The session closes over the very token whose identity was just returned by the provider.
        return Session(PROVIDER, seen['account'], partial(self._complete, token, seen['account']))

    def _complete(self, token, principal, *, model, messages, max_tokens, timeout):
        del max_tokens  # The Codex backend rejects max_output_tokens (Hermes transports/codex.py omits it).
        system = ''.join(m['content'] for m in messages if m['role'] == 'system')
        body = {'model': model, 'instructions': system or 'Answer briefly.', 'store': False, 'stream': True,
                'input': [{'type': 'message', 'role': 'user',
                           'content': [{'type': 'input_text', 'text': m['content']}]}
                          for m in messages if m['role'] == 'user']}
        if self.reasoning_effort:
            body['reasoning'] = {'effort': self.reasoning_effort}
        conn = _connect(self.backend, timeout)
        try:
            conn.request('POST', urlsplit(self.backend).path.rstrip('/') + RESPONSES_PATH, json.dumps(body),
                         dict(_headers(token, principal), Accept='text/event-stream',
                              **{'Content-Type': 'application/json'}))
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError('upstream_http_status')
            event = _final_event(response)
        finally:
            conn.close()
        if event is None:
            raise Refusal(502, 'unusable_reply')
        return codex_final(event, principal)


def enroll_codex(meter_account_sha12, *, token_source=None, backend=BACKEND, timeout=15):
    """Bind to the account the token really is, if its provider email is the routing meter's account.

    No inference. `meter_account_sha12` is the masked email the routing ledger meters for the `codex`
    seat (home tools/routing-live MBP_CODEX_ACCOUNT), supplied by the caller, never from POST data.
    """
    token = (token_source or auth_json_token())()
    seen = identify(backend, token, jwt_account_hint(token), timeout)
    if not seen or not seen['account'] or not seen['email']:
        raise EnrollmentError('identity_unavailable')
    if sha12(seen['email']) != meter_account_sha12:
        raise EnrollmentError('ledger_account_mismatch')
    connector = CodexConnector(seen['account'], token_source, backend)
    return Binding(connector.principal, connector.prepare)
