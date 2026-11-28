"""Fast transport controls without an installed Hermes, provider, or browser."""
import asyncio
import os
import socket
import subprocess
import sys
from types import SimpleNamespace
import unittest

from .guest_client import GuestHermes, GuestUnavailable, frame


class GuestProfileTest(unittest.TestCase):
    def test_only_dedicated_profile_names_are_accepted(self):
        probe = "from meetings.guest_profile import GUEST_PROFILE_NAME; print(GUEST_PROFILE_NAME)"
        for name, expected in (("", "guest"), ("guest-fixture", "guest-fixture"),
                               ("owner", None), ("guest-../owner", None)):
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, "-B", "-c", probe],
                                        env={**os.environ, "MEETINGS_GUEST_PROFILE": name},
                                        capture_output=True, text=True, timeout=5)
                if expected is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("invalid MEETINGS_GUEST_PROFILE name", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), expected)


class GuestClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_wrong_request_id_closes_pipe_without_resend(self):
        a, b = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=a)
        peer_reader, peer_writer = await asyncio.open_connection(sock=b)
        client = GuestHermes(SimpleNamespace(returncode=None), reader, writer, 1, None)
        try:
            pending = asyncio.create_task(client.answer("First question"))
            self.assertIn(b"First question", await asyncio.wait_for(peer_reader.readline(), 1))
            peer_writer.write(frame({"id": "not-the-original-id", "text": "Do not display"}))
            await peer_writer.drain()
            with self.assertRaises(GuestUnavailable):
                await pending
            with self.assertRaises(GuestUnavailable):
                await client.answer("Do not send")
            self.assertEqual(await asyncio.wait_for(peer_reader.read(), 1), b"")
        finally:
            writer.close()
            peer_writer.close()
            await writer.wait_closed()
            await peer_writer.wait_closed()

    async def test_untrusted_routes_rejected_before_launch(self):
        for url in ("http://127.0.0.1:18644/v1", "http://127.0.0.1:8644/v1",
                    "http://localhost:8899/v1", "http://127.0.0.1:8899/v1/../v1", "https://example.org/v1"):
            with self.subTest(url=url), self.assertRaises(GuestUnavailable):
                await GuestHermes.start(python=None, hermes_source=None, installed_guest=None,
                                        scratch=None, provider_url=url, model="local-model")
