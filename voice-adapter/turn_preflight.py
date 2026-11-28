"""Optional local, read-only context provider. No request text in argv or logs."""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys


OPENING = ("For quota, worker capacity, tool health, infrastructure or skill recommendations, "
           "use the current turn preflight. If it has not arrived, hand the question "
           "to the host instead of guessing or using a previous turn’s preflight.")


def enabled() -> bool:
    return bool(os.environ.get("Z0LIVE_PREFLIGHT_SCRIPT")) and os.environ.get("PREFLIGHT", "").lower() != "off"


def resource_question(request: str) -> bool:
    """Do not let a generic job-count shortcut answer a quota/admission question."""
    return bool(re.search(r"\b(?:credits?|quotas?|boat(?:\.dev)?|bot\.dev|worker capacity|which skills?|"
                          r"what skills?|free[- ](?:model|tier))\b", request, re.I))


async def read(request: str, profile: str) -> str:
    script = os.environ.get("Z0LIVE_PREFLIGHT_SCRIPT")
    if not script or not enabled():
        return ""
    try:
        result = await asyncio.wait_for(asyncio.to_thread(
            subprocess.run, [sys.executable, "-I", script, "brief", "--voice", "--stdin"],
            input=request[:2000], text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=1.0, env={**os.environ, "PREFLIGHT_PROFILE": profile},
        ), timeout=1.2)
    except (OSError, subprocess.TimeoutExpired, TimeoutError, UnicodeError):
        return ""
    text = result.stdout.strip()
    if result.returncode == 0 and len(text) <= 4000 and text.startswith("<preflight ") and text.endswith("</preflight>"):
        return text
    return ""
