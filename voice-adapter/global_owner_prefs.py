"""Voice-side client of the shared owner preference CLI; no store/parser here."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

HELPER = Path.home() / '.local/state/z0int/lib/owner_prefs.py'
TIMEOUT = 0.75


def is_owner(identity):
    """Only compare the principal returned by dashboard bearer validation."""
    user_id = os.environ.get('Z0LIVE_OWNER_USER_ID')
    provider = os.environ.get('Z0LIVE_OWNER_AUTH_PROVIDER')
    return bool(user_id and provider and provider != 'loopback' and identity.get('user_id') == user_id
                and identity.get('provider') == provider)


def _run(*args):
    helper = Path(os.environ.get('OWNER_PREFS_HELPER') or HELPER).expanduser()
    try:
        if helper.is_file():
            return subprocess.run(
                [sys.executable, str(helper), *args], check=True, timeout=TIMEOUT,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                encoding='utf-8',
            ).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        # Missing, incompatible or slow helper must not affect normal voice traffic.
        # Do not log errors containing the capture argv or CLI output.
        pass
    return ''


async def render():
    text = await asyncio.to_thread(_run, 'render', '--surface', 'voice')
    # Do not accept output from the pre-contract renderer, which appended stored
    # quotes to each rule. The shared helper owns normalization and expiry.
    return text if len(text) <= 8000 and '; Kevin: "' not in text else ''


async def capture(text):
    if text.strip() and len(text) <= 16000 and '\0' not in text:
        output = await asyncio.to_thread(_run, 'capture', '--source', 'voice', '--text=' + text)
        try:
            receipt = json.loads(output)
        except ValueError:
            return False
        return isinstance(receipt, dict) and bool(receipt) and 'error' not in receipt
    return False
