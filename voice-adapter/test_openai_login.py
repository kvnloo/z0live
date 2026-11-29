"""Exercise the voice auth boundary with an isolated, synthetic Hermes runtime."""
import base64
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mobile_live as live


def jwt(seconds):
    payload = json.dumps({"exp": time.time() + seconds, "https://api.openai.com/auth": {
        "chatgpt_account_id": "fixture-workspace"}}).encode()
    return "fixture." + base64.urlsafe_b64encode(payload).decode().rstrip("=") + ".fixture"


class OpenAILoginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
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
            "def resolve_profile_env(name):\n    assert name == 'voice-fixture'\n    return '/fixture/profile'\n")
        (package / "auth.py").write_text('''
import json, os

def resolve_codex_runtime_credentials(*, refresh_if_expiring):
    assert refresh_if_expiring and os.environ['HERMES_HOME'] == '/fixture/profile'
    assert not os.path.exists(os.path.join(os.environ['CODEX_HOME'], 'auth.json'))
    state = json.loads(os.environ['FIXTURE_LOGIN'])
    if not state:
        raise RuntimeError('missing login: sensitive-provider-diagnostic')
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
