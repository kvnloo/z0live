"""Passthru's loopback client for the TV share authority."""
import asyncio
import os
from pathlib import Path
import re

import aiohttp

READY_SECONDS = 2
CAP_PATH = re.compile(r"/share/[A-Za-z0-9_-]{43}")


class ShareUnavailable(Exception):
    pass


class ShareTV:
    def __init__(self, port=None, token_path=None):
        self.port = port
        self.token_path = token_path

    @property
    def origin(self):
        return f"http://127.0.0.1:{int(self.port or os.environ.get('Z0LIVE_TV_PORT', '8793'))}"

    async def request(self, verb, body=None):
        path = self.token_path or Path.home() / ".config/z0live/tv-token"
        try:
            token = path.read_text().strip()
            if not token:
                raise ValueError
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=READY_SECONDS)) as http:
                async with http.request("GET" if body is None else "POST", self.origin + "/api/share/" + verb,
                                        json=body, headers={"Authorization": f"Bearer {token}"},
                                        allow_redirects=False) as response:
                    if response.status != 200:
                        raise ValueError
                    data = await response.json()
                    if not isinstance(data, dict) or type(data.get("epoch")) is not int or data["epoch"] < 0:
                        raise ValueError
                    return data
        except (OSError, ValueError, aiohttp.ClientError, TimeoutError):
            raise ShareUnavailable from None

    async def ready(self, epoch):
        while True:
            data = await self.request(f"ready?epoch={epoch}")
            if data["epoch"] != epoch or type(data.get("ready")) is not bool:
                raise ShareUnavailable
            if data["ready"]:
                return
            await asyncio.sleep(.05)

    async def surface(self, key):
        data = await self.request("surface", {"key": key})
        path = data.get("url")
        if not isinstance(path, str) or not CAP_PATH.fullmatch(path):
            raise ShareUnavailable
        return data["epoch"], self.origin + path
