"""Optional local, read-only context provider. No request text in argv or logs.

Private by construction: a profile gets the preflight only when it is listed in Z0LIVE_PREFLIGHT_PROFILES
(comma-separated). A configured script alone opts nobody in, and the shared "guest" profile never qualifies,
so a guest or multi-caller room never hears private quota, skills or infrastructure.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys


OPENING = ("For quota, worker capacity, tool health, infrastructure or skill recommendations, "
           "use the current turn preflight. If it has not arrived, hand the question "
           "to the host instead of guessing or using a previous turn’s preflight.")

SHARED_PROFILES = frozenset({"guest"})

# "bot dev" / "bot.dev" are how speech recognition hears the sandbox service; "bot" alone is not it.
RESOURCE = re.compile(r"\b(?:credits?|quotas?|boat(?:[ .]dev)?|bot[ .]dev|worker capacity|which skills?|"
                      r"what skills?|free[- ](?:model|tier))\b", re.I)


def enabled() -> bool:
    return bool(os.environ.get("Z0LIVE_PREFLIGHT_SCRIPT")) and os.environ.get("PREFLIGHT", "").lower() != "off"


def opted_in() -> frozenset[str]:
    raw = os.environ.get("Z0LIVE_PREFLIGHT_PROFILES", "")
    return frozenset(p.strip() for p in raw.split(",") if p.strip()) - SHARED_PROFILES


def allowed(profile: str) -> bool:
    """This call's profile receives the preflight: enabled, explicitly opted in, never a shared profile."""
    return enabled() and bool(profile) and profile in opted_in()


def resource_question(request: str) -> bool:
    """Do not let a generic job-count shortcut answer a quota/admission question."""
    return bool(RESOURCE.search(request or ""))


async def read(request: str, profile: str) -> str:
    script = os.environ.get("Z0LIVE_PREFLIGHT_SCRIPT")
    if not script or not allowed(profile):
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
