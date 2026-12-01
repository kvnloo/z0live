"""Resolve the desktop broker's OpenAI login using the shared Hermes helper."""
import json
import os
from pathlib import Path
import re
import subprocess


def credentials() -> tuple[str, str]:
    profile = (os.environ.get("Z0LIVE_OPENAI_HERMES_PROFILE", "").strip()
               or os.environ.get("Z0LIVE_PRIMARY_HOST_PROFILE", "").strip())
    if profile == "default" or not re.fullmatch(r"[a-zA-Z0-9_-]+", profile):
        raise RuntimeError("Set Z0LIVE_OPENAI_HERMES_PROFILE or Z0LIVE_PRIMARY_HOST_PROFILE "
                           "to a named Hermes profile with an OpenAI login")

    launcher = os.environ.get("Z0LIVE_HERMES_BIN") or str(Path.home() / ".local/bin/hermes")
    helper = Path(__file__).resolve().parents[2] / "voice-adapter/openai_login.py"
    env = os.environ.copy()
    if env.get("Z0LIVE_HERMES_SOURCE"):
        env["HERMES_AGENT_SOURCE"] = env["Z0LIVE_HERMES_SOURCE"]
    try:
        runtime = json.loads(subprocess.check_output(
            [launcher, "--print-runtime-command"], text=True, timeout=5,
            stderr=subprocess.DEVNULL,
        ))
        if not isinstance(runtime, list) or not runtime or not isinstance(runtime[0], str):
            raise ValueError("invalid Hermes runtime command")
        login = json.loads(subprocess.check_output(
            [runtime[0], "-I", str(helper), profile], text=True, timeout=40,
            stderr=subprocess.DEVNULL, env=env,
        ))
        token, account = login["access_token"], login["account_id"]
        if not all(isinstance(value, str) and value and value.isascii() and value.isprintable()
                   for value in (token, account)):
            raise ValueError("invalid Hermes login response")
        return token, account
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # Neither child stream is safe to put in broker logs or HTTP errors.
        raise RuntimeError(f"Hermes openai-codex login unavailable for profile {profile!r}") from None
