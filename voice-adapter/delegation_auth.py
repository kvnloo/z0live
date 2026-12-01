"""Use the native caller's one-use dashboard tickets before submitting work."""
import asyncio
import re
import uuid
from urllib.parse import urlsplit

from aiohttp import ClientError, WSServerHandshakeError

REQUEST = 'z0live.auth.ticket.request'
REPLY = 'z0live.auth.ticket.reply'


class CallTickets:
    def __init__(self, send):
        self.send = send
        self.pending = {}

    async def next(self):
        nonce = uuid.uuid4().hex
        result = self.pending[nonce] = asyncio.get_running_loop().create_future()
        try:
            self.send({'type': REQUEST, 'id': nonce})
            ticket = await asyncio.wait_for(result, 3)
        except TimeoutError:
            raise OSError('caller did not return a dashboard ticket') from None
        finally:
            self.pending.pop(nonce, None)
        if not ticket:
            raise OSError('caller could not mint a dashboard ticket')
        return ticket

    def receive(self, event):
        nonce, ticket = event.get('id'), event.get('ticket')
        future = self.pending.get(nonce) if isinstance(nonce, str) else None
        if future is not None and not future.done():
            future.set_result(ticket if isinstance(ticket, str) and re.fullmatch(r'[\w.-]{1,512}', ticket, re.ASCII) else '')


async def connect(http, url, token, profile):
    headers = {'X-Hermes-Profile': profile} if profile else {}
    params = {'profile': profile} if profile else {}

    async def dial(bearer='', ticket=''):
        protocols = ('hermes-gateway-v1', 'hermes-gateway-ticket.' + ticket) if ticket else ()
        try:
            return await http.ws_connect(url, params={**params, **({'token': bearer} if not ticket else {})},
                                         headers=headers, **({'protocols': protocols} if protocols else {}),
                                         heartbeat=30, max_msg_size=0)
        except WSServerHandshakeError as exc:
            raise HandshakeRefused(exc.status) from None
        except ClientError as exc:
            raise OSError(f'dashboard WebSocket connection failed: {type(exc).__name__}') from None

    if not isinstance(token, CallTickets):
        return await dial(bearer=token)
    if urlsplit(url).hostname not in ('127.0.0.1', '::1'):
        raise OSError('dashboard ticket route is not loopback')
    try:
        return await dial(ticket=await token.next())
    except HandshakeRefused as exc:
        if exc.status != 403:
            raise
    return await dial(ticket=await token.next())


class HandshakeRefused(OSError):
    def __init__(self, status):
        self.status = status
        super().__init__(f'dashboard WebSocket HTTP {status}')
