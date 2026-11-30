"""Send an explicit artifact request to the Studio's TV server."""
import asyncio
import re
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout

COMMAND = re.compile(r"(?:please\s+)?(?:pull up|show (?:the )?artifact)\s+(.+)", re.IGNORECASE)
TOPIC_CHANGE = re.compile(r"(?:let['’]s (?:move on|switch topics)|moving on|new topic|hide the artifact)(?:\b|$)", re.IGNORECASE)


def topic_change(text):
    return bool(TOPIC_CHANGE.match(text.strip()))


def target(text):
    match = COMMAND.fullmatch(text.strip())
    if not match:
        return None
    locator = match[1].rstrip(".?!").strip().strip("`\"“”")
    return locator if locator else None


async def show(base, call_id, locator, token_file=None):
    parsed = urlsplit(base)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.username or parsed.password:
        return False, "The TV server is not configured on Studio loopback."
    try:
        token = (token_file or Path.home() / ".config/z0live/tv-token").read_text().strip()
        if not token:
            raise ValueError
        async with ClientSession(timeout=ClientTimeout(total=3)) as client:
            async with client.post(base.rstrip("/") + "/api/voice-artifact",
                                   json={"call_id": call_id, "locator": locator},
                                   headers={"Authorization": "Bearer " + token}, allow_redirects=False) as response:
                if response.status in (200, 400, 409, 422):
                    receipt = await response.json()
                    if response.status == 200 and receipt.get("ok") is True:
                        return True, "It's in Ephemeral on the TV."
                    if error := receipt.get("error"):
                        return False, str(error)[:200]
    except (OSError, ValueError, ClientError, asyncio.TimeoutError):
        pass
    return False, "I couldn't reach the TV artifact display."
