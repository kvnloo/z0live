"""Credentials for new dashboard sockets; a refusal here cannot replay a submitted turn."""
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, WSServerHandshakeError


@dataclass(frozen=True)
class Credential:
    app: str = field(repr=False)
    service_file: Path | None = None

    @classmethod
    def for_call(cls, app, profile, identity):
        expected = tuple(os.environ.get(k, '') for k in (
            'Z0LIVE_DELEGATION_PROFILE', 'Z0LIVE_DELEGATION_PROVIDER', 'Z0LIVE_DELEGATION_USER_ID'))
        path = os.environ.get('Z0LIVE_DELEGATION_TOKEN_FILE', '')
        actual = (profile, identity.get('provider'), identity.get('user_id'))
        return cls(app, Path(path) if path and all(expected) and actual == expected else None)

    def current(self, fallback):
        if self.service_file is None:
            return fallback
        try:
            return self.service_file.read_text().strip() or fallback
        except OSError:
            return fallback


async def connect(http, url, token, profile):
    headers = {'X-Hermes-Profile': profile} if profile else {}
    params = {'profile': profile} if profile else {}

    async def dial(value):
        try:
            return await http.ws_connect(url, params={**params, 'token': value}, headers=headers,
                                         heartbeat=30, max_msg_size=0)
        except WSServerHandshakeError as exc:
            # Its request_info contains the bearer query parameter. Never propagate it to a trace.
            raise HandshakeRefused(exc.status) from None
        except ClientError as exc:
            raise OSError(f'dashboard WebSocket connection failed: {type(exc).__name__}') from None

    local = urlsplit(url).hostname in ('127.0.0.1', '::1')
    credential = token if isinstance(token, Credential) else Credential(token)
    if not local or credential.service_file is None:
        return await dial(credential.app)
    first = credential.current(credential.app)
    try:
        return await dial(first)
    except HandshakeRefused as exc:
        if exc.status != 403:
            raise
        second = credential.current(credential.app)
        if second == first:
            raise
        return await dial(second)


class HandshakeRefused(OSError):
    def __init__(self, status):
        self.status = status
        super().__init__(f'dashboard WebSocket HTTP {status}')
