"""Private phone-call presentation of the existing approval-telegram inbox."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sys
import time

import needs_voice

# The PATH's `approvals` may be the legacy ntfy inbox. Never use it here.
CLI = Path(os.environ.get("Z0LIVE_TELEGRAM_APPROVALS_CLI", str(Path.home() /
    "workspace/repos/home/plugins/approval-telegram/bin/approvals")))
OWNER_USER_ID = os.environ.get("Z0LIVE_APPROVAL_OWNER_USER_ID", "")
OWNER_PROVIDER = os.environ.get("Z0LIVE_APPROVAL_OWNER_PROVIDER", "")
POLL_S = 2
HEX = re.compile(r"[0-9a-f]{16}")
DECISION = re.compile(r"(approve|deny)\s+([a-f0-9\s-]+)", re.I)
DIGITS = dict(zip("zero one two three four five six seven eight nine".split(), "0123456789"))


def is_owner(identity):
    return bool(OWNER_USER_ID and OWNER_USER_ID != "local" and OWNER_PROVIDER and OWNER_PROVIDER != "loopback"
                and identity.get("user_id") == OWNER_USER_ID and identity.get("provider") == OWNER_PROVIDER)


def private_phone(call):
    return (getattr(call, "profile", None) == "tek" and getattr(call, "approval_owner", False)
            and getattr(call, "client", None) == "phone" and not call.closed
            and not call.multi and call.people == 1 and not call.guest and not call.duplex
            and not (call.passthru and call.passthru.active))


def decision(text):
    words = text.strip().lower().rstrip(".!?").split()
    if not words:
        return None
    normalized = " ".join(DIGITS[word] if word in DIGITS else word for word in words)
    match = DECISION.fullmatch(normalized)
    if match:
        action, code = match.groups()
        code = re.sub(r"[\s-]", "", code)
        if re.fullmatch(r"[0-9a-f]{8}", code):
            return action, code
    return None


async def cli(*args):
    proc = await asyncio.create_subprocess_exec(sys.executable, "-I", str(CLI), *args,
                                              stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 2)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode:
        raise RuntimeError("approval inbox rejected request")
    return out


def prompt(row, now):
    fields = row.get("fields") or {}
    what = " ".join(str(fields.get("KEVIN") or row.get("description") or "No action summary provided").split())[:180]
    risk = " ".join(str(fields.get("RISK") or "not specified; review the Telegram copy if unsure").split())[:120]
    left = max(0, int(row["expires"] - now))
    duration = f"about {left // 60} minutes" if left >= 120 else f"{left} seconds"
    # Spell this particular user-facing code; the normal speech scrubber still strips internal identifiers.
    code = " ".join(row["id16"][:8])
    return f"Approval needed for {what}. Risk: {risk}. {duration} left. Approval code: {code}."


async def watch(call):
    announced = call.__dict__.setdefault("telegram_approvals_announced", set())
    while private_phone(call):
        try:
            if call.mobile.connectionState == "connected" and call.card_floor_free(time.monotonic()):
                rows = json.loads(await cli("--json"))
                now = time.time()
                # Wait for Telegram's send to succeed; the transport fails closed if the send fails.
                if private_phone(call) and call.card_floor_free(time.monotonic()):
                    for row in rows:
                        rid = row["id16"]
                        if (not HEX.fullmatch(rid) or rid in announced or not row.get("message_id")
                                or row["expires"] <= now + 4):
                            continue
                        # Pending approvals are the explicit exception to 'voice never speaks first'.
                        heard = call.heard_user
                        call.heard_user = True
                        delivered = False
                        try:
                            delivered = await needs_voice.speak(call, prompt(row, now))
                        finally:
                            if not delivered and not heard and not call.protocol.user_open:
                                call.heard_user = False
                        if delivered:
                            announced.add(rid)
                            call.handed_at = time.monotonic()
                            call.trace("telegram_approval.announced", approval=rid[:8])
                        break  # one announcement per idle floor window
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, TimeoutError) as exc:
            call.trace("telegram_approval.inbox_unavailable", error=type(exc).__name__)
        await asyncio.sleep(POLL_S)


def handle(call, text):
    answer = decision(text)
    if not answer or not private_phone(call):
        return False
    action, code = answer
    now = time.monotonic()
    ids = [rid for rid in call.__dict__.get("telegram_approvals_announced", ()) if rid.startswith(code)]
    if (not call.muted and now - call.input_loud_at < 10 and now - call.output_loud_at >= .5
            and len(ids) == 1 and (not call.passthru or now - call.passthru.room.loud_at >= 4)):
        call.spawn(resolve(call, action, ids[0]))
    else:
        call.trace("telegram_approval.refused", approval=code)
    return True  # never delegate a matched decision to a model for reinterpretation


async def resolve(call, action, rid):
    if not private_phone(call) or call.muted:
        return
    try:
        await cli(action, rid)
        sent = True
    except (OSError, RuntimeError, TimeoutError):
        sent = False
    call.trace("telegram_approval.answer", approval=rid[:8], action=action, submitted=sent)
    if private_phone(call):
        await needs_voice.speak(call, f"{action.capitalize()} sent." if sent else
                                "That approval is no longer available. I did not submit a decision.")
