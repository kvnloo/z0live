"""Exercise the voice auth boundary with an isolated, synthetic Hermes runtime."""
import asyncio
import base64
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientSession
from aiohttp.test_utils import TestServer

import dashboard_proxy
import mobile_live as live
import rolling_restart
from test_rolling_restart import InProcessJobs
from voice_slots import Route, Slots


def jwt(seconds):
    payload = json.dumps({"exp": time.time() + seconds, "https://api.openai.com/auth": {
        "chatgpt_account_id": "fixture-workspace"}}).encode()
    return "fixture." + base64.urlsafe_b64encode(payload).decode().rstrip("=") + ".fixture"


class OpenAILoginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        live._LOGIN_CACHE.clear()
        self.addCleanup(live._LOGIN_CACHE.clear)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cli = self.root / "legacy"
        self.cli.mkdir()
        self.legacy = self.cli / "auth.json"
        self.legacy_token = jwt(7200)
        self.legacy.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "access_token": self.legacy_token}}))
        package = self.root / "hermes_cli"
        package.mkdir()
        (package / "__init__.py").touch()
        (self.root / "hermes_bootstrap.py").touch()
        (package / "profiles.py").write_text(
            "import os\n"
            "def resolve_profile_env(name):\n"
            "    assert name == os.environ.get('FIXTURE_PROFILE', 'voice-fixture'), name\n"
            "    return '/fixture/profile'\n")
        (package / "auth.py").write_text('''
import json, os, sys

def resolve_codex_runtime_credentials(*, refresh_if_expiring):
    assert refresh_if_expiring and os.environ['HERMES_HOME'] == '/fixture/profile'
    assert not os.path.exists(os.path.join(os.environ['CODEX_HOME'], 'auth.json'))
    state = json.loads(os.environ['FIXTURE_LOGIN'])
    print('sensitive-provider-diagnostic', file=sys.stderr)
    if not state:
        raise RuntimeError('missing login: sensitive-provider-diagnostic')
    print(state['token'])
    return {'api_key': state.get('refreshed', state['token']), 'provider': 'openai-codex',
            'base_url': state.get('base_url', 'https://chatgpt.com/backend-api/codex'),
            'refresh_token': 'must-not-leave-the-helper'}
''')
        # Real child execution; only the Hermes launcher and installed modules are fixtures.
        launcher = self.root / "hermes"
        launcher.write_text(f"#!{sys.executable}\nimport json,sys\n"
                            "assert sys.argv[1:] == ['--print-runtime-command']\n"
                            "print(json.dumps([sys.executable]))\n")
        launcher.chmod(0o700)
        self.enterContext(patch.object(live, "HERMES_BIN", str(launcher)))
        self.enterContext(patch.dict(os.environ, {
            "PATH": str(self.root), "CODEX_HOME": str(self.cli), "FIXTURE_LOGIN": "{}",
            "Z0LIVE_CODEX_CLI_FALLBACK": "0", "Z0LIVE_OPENAI_HERMES_PROFILE": "voice-fixture",
            "HERMES_AGENT_SOURCE": str(self.root),
        }))

    def test_valid_hermes_token_with_no_codex_executable_on_path(self):
        token = jwt(3600)
        os.environ["FIXTURE_LOGIN"] = json.dumps({"token": token})
        self.assertIsNone(shutil.which("codex"))
        headers = live.codex_headers()
        self.assertEqual(headers["Authorization"], "Bearer " + token)
        self.assertEqual(headers["chatgpt-account-id"], "fixture-workspace")

    def test_near_expiry_uses_the_token_returned_after_hermes_refresh(self):
        fresh = jwt(3600)
        os.environ["FIXTURE_LOGIN"] = json.dumps({"token": jwt(10), "refreshed": fresh})
        self.assertEqual(live.codex_headers()["Authorization"], "Bearer " + fresh)

    def test_login_helper_runs_once_while_the_token_is_fresh(self):
        """The helper imports Hermes (5-15 s on 11-29): /status and the call must share one spawn."""
        os.environ["FIXTURE_LOGIN"] = json.dumps({"token": jwt(3600)})
        with patch.object(live, "_spawn_hermes_openai_login", wraps=live._spawn_hermes_openai_login) as spawn:
            first = live.codex_headers()
            os.environ["FIXTURE_LOGIN"] = "{}"  # a second spawn would now fail
            second = live.codex_headers()
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(first["Authorization"], second["Authorization"])

    def test_login_helper_runs_again_inside_the_expiry_margin(self):
        os.environ["FIXTURE_LOGIN"] = json.dumps({"token": jwt(120)})  # exp inside LOGIN_REUSE_MARGIN
        fresh = jwt(3600)
        with patch.object(live, "_spawn_hermes_openai_login", wraps=live._spawn_hermes_openai_login) as spawn:
            live.codex_headers()
            os.environ["FIXTURE_LOGIN"] = json.dumps({"token": fresh})
            self.assertEqual(live.codex_headers()["Authorization"], "Bearer " + fresh)
        self.assertEqual(spawn.call_count, 2)

    async def test_concurrent_status_and_call_share_one_spawn(self):
        os.environ["FIXTURE_LOGIN"] = json.dumps({"token": jwt(3600)})
        with patch.object(live, "_spawn_hermes_openai_login", wraps=live._spawn_hermes_openai_login) as spawn:
            await asyncio.gather(*(live.asyncio.to_thread(live.codex_headers) for _ in range(3)))
        self.assertEqual(spawn.call_count, 1)

    def test_sdp_candidates_lists_addresses_only(self):
        sdp = "v=0\r\na=ice-pwd:secret\r\na=candidate:1 1 UDP 2122252543 192.168.1.11 60504 typ host\r\n"
        self.assertEqual(live.sdp_candidates(sdp), ["host 192.168.1.11:60504/udp"])

    def test_unset_override_uses_signed_in_primary_profile(self):
        del os.environ["Z0LIVE_OPENAI_HERMES_PROFILE"]
        token = jwt(3600)
        os.environ.update(Z0LIVE_PRIMARY_HOST_PROFILE="poteto", FIXTURE_PROFILE="poteto",
                          FIXTURE_LOGIN=json.dumps({"token": token}))
        self.assertEqual(live.codex_headers()["Authorization"], "Bearer " + token)

    def test_explicit_override_wins_over_primary(self):
        os.environ.update(Z0LIVE_PRIMARY_HOST_PROFILE="poteto", FIXTURE_LOGIN=json.dumps({"token": jwt(3600)}))
        self.assertEqual(live.codex_headers()["chatgpt-account-id"], "fixture-workspace")

    def test_missing_host_profile_fails_even_if_legacy_fallback_is_enabled(self):
        os.environ.pop("Z0LIVE_PRIMARY_HOST_PROFILE", None)
        del os.environ["Z0LIVE_OPENAI_HERMES_PROFILE"]
        os.environ["Z0LIVE_CODEX_CLI_FALLBACK"] = "1"
        with self.assertRaisesRegex(RuntimeError, "Z0LIVE_OPENAI_HERMES_PROFILE or Z0LIVE_PRIMARY_HOST_PROFILE"):
            live.codex_headers()

    async def test_missing_hermes_login_returns_profile_specific_503_without_legacy(self):
        async def start(*_args):
            await live.asyncio.to_thread(live.codex_headers)

        request = MagicMock()
        request.app = {"manager": MagicMock(draining=False, calls={})}
        request.headers = {"X-Hermes-Profile": "client-profile"}
        request.query = {}
        request.json = AsyncMock(return_value={"sdp": "v=0"})
        with patch.object(live, "authenticate", new_callable=AsyncMock), patch.object(live, "Call") as call:
            call.return_value.start = start
            call.return_value.close = AsyncMock()
            response = await live.session(request)
        self.assertEqual(response.status, 503)
        self.assertEqual(json.loads(response.text or "{}")["detail"],
                         "Hermes openai-codex login unavailable for profile 'voice-fixture'")

    def test_legacy_login_is_an_explicit_fallback(self):
        os.environ["Z0LIVE_CODEX_CLI_FALLBACK"] = "1"
        self.assertEqual(live.codex_headers()["Authorization"], "Bearer " + self.legacy_token)

    def test_rejects_credentials_routed_to_another_host(self):
        os.environ["FIXTURE_LOGIN"] = json.dumps({"token": jwt(3600), "base_url": "https://gateway.example"})
        with self.assertRaisesRegex(RuntimeError, "voice-fixture"):
            live.codex_headers()

    async def test_readiness_checks_the_primary_login_without_exposing_credentials(self):
        del os.environ["Z0LIVE_OPENAI_HERMES_PROFILE"]
        os.environ.update(Z0LIVE_PRIMARY_HOST_PROFILE="poteto", FIXTURE_PROFILE="poteto",
                          Z0LIVE_CODEX_CLI_FALLBACK="1")
        server = await self.enterAsyncContext(TestServer(live.make_app()))
        http = await self.enterAsyncContext(ClientSession())

        async def ready():
            async with http.get(server.make_url("/_z0live/ready")) as response:
                return response.status, await response.json()

        with (self.assertLogs(live.LOG, level="WARNING") as logs,
              patch.object(live, "codex_headers") as headers,
              patch.object(live, "time", wraps=time) as clock):
            self.assertEqual(await ready(), (503, {"ready": False, "pid": os.getpid()}))
            token = jwt(3600)
            os.environ["FIXTURE_LOGIN"] = json.dumps({"token": token})
            self.assertEqual(await ready(), (200, {"ready": True, "pid": os.getpid()}))
            os.environ["FIXTURE_LOGIN"] = "{}"
            self.assertEqual(await ready(), (200, {"ready": True, "pid": os.getpid()}))
            clock.monotonic.side_effect = lambda: time.monotonic() + 60
            self.assertEqual(await ready(), (503, {"ready": False, "pid": os.getpid()}))
            headers.assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("profile 'poteto'", text)
        self.assertNotIn("sensitive-provider-diagnostic", text)
        self.assertNotIn(token, text)

    async def test_rolling_restart_keeps_old_slot_when_staged_login_is_missing(self):
        sockets = {}
        for _ in range(2):
            sock = self.enterContext(socket.socket())
            sock.bind(("127.0.0.1", 0))
            sockets[sock.getsockname()[1]] = sock
        old, new = sockets
        slots = Slots(self.root, (old, new))
        slots.write(Route(old))
        jobs = InProcessJobs(asyncio.get_running_loop(), sockets)
        jobs.start(old)

        async def stop_jobs():
            for port in jobs.tasks:
                jobs.stop(port)
            await asyncio.gather(*(asyncio.wrap_future(task) for task in jobs.tasks.values()))

        self.addAsyncCleanup(stop_jobs)
        proxy = await self.enterAsyncContext(TestServer(dashboard_proxy.make_app(slots)))
        http = await self.enterAsyncContext(ClientSession())
        async with asyncio.timeout(5):
            while "manager" not in jobs.apps[old]:
                await asyncio.sleep(0.02)

        release = self.root / "prepared-release"
        python = release / "voice-adapter/.venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        (release / "voice-adapter/mobile_live.py").touch()
        (release / "desktop").mkdir()

        wait_for = rolling_restart.wait_for
        with patch.object(rolling_restart, "wait_for", side_effect=lambda check, _, error: wait_for(check, 1.5, error)):
            with self.assertRaisesRegex(RuntimeError, f"Slot {new} is not ready; route unchanged"):
                await asyncio.to_thread(rolling_restart.roll, slots, jobs, release, proxy.port)
        self.assertEqual(slots.read(), Route(old, "staging"))
        self.assertFalse(jobs.stops[old].is_set())
        async with http.get(proxy.make_url("/api/audio/voice-live/status")) as response:
            self.assertEqual(response.status, 401)
            self.assertEqual(response.headers["X-Z0Live-Voice-Port"], str(old))
