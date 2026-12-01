"""Open an authenticated dashboard socket without exposing credentials in errors."""
from urllib.parse import urlsplit, urlunsplit

from aiohttp import ClientError, ClientTimeout, WSServerHandshakeError


class SocketUnavailable(OSError):
    pass


async def connect(http, url, token, profile):
    scope = {"profile": profile} if profile else {}
    headers = {"X-Hermes-Profile": profile} if profile else {}
    async def dial(**kw):
        return await http.ws_connect(url, headers=headers, heartbeat=30, max_msg_size=0, **kw)

    try:
        return await dial(params={"token": token, **scope})
    except WSServerHandshakeError as exc:
        if exc.status != 403 or not token:
            raise SocketUnavailable(f"dashboard socket HTTP {exc.status}") from None
    except (ClientError, TimeoutError) as exc:
        raise SocketUnavailable(f"dashboard socket {type(exc).__name__}") from None

    address = urlsplit(url)
    if address.path != "/api/ws" or address.username or address.query or address.fragment:
        raise SocketUnavailable("dashboard socket HTTP 403")
    ticket_url = urlunsplit(("https" if address.scheme == "wss" else "http", address.netloc,
                            "/api/auth/ws-ticket", "", ""))
    try:
        async with http.post(ticket_url, headers={**headers, "Authorization": f"Bearer {token}"},
                             timeout=ClientTimeout(total=3), allow_redirects=False) as reply:
            if reply.status != 200:
                raise SocketUnavailable(f"dashboard socket ticket HTTP {reply.status}")
            ticket = (await reply.json())["ticket"]
            if not isinstance(ticket, str) or not ticket:
                raise ValueError("invalid ticket")
        return await dial(params=scope, protocols=("hermes-gateway-v1", "hermes-gateway-ticket." + ticket))
    except WSServerHandshakeError as exc:
        raise SocketUnavailable(f"dashboard socket ticket upgrade HTTP {exc.status}") from None
    except (ClientError, KeyError, TypeError, ValueError, TimeoutError) as exc:
        raise SocketUnavailable(f"dashboard socket ticket {type(exc).__name__}") from None
