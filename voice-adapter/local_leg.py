"""The local voice engine as the call's voice model (z0live.lanes.v1 `lanes.voice.actor = on_device`).

LocalLeg is GrokLeg pointed at local_voice_server.py on loopback (no auth): the same OpenAI-Realtime events,
so lanes, the brief and Hermes delegation run unchanged. The server reads every function_call_output aloud
verbatim, so a second answer for one request is just another output (Grok needs a "say this aloud" update).

Admission: the engine only runs when the host can carry it. `admit()` is called once at call start; any
refusal falls back to GPT-Live for that call (traced as engine.unavailable), so a loaded Studio never
breaks a call mid-way. Measured 12-01: the cascade broke (p95 3-11 s) at 1-min load 25-29 on the 18-core
Studio and held at ~10.
"""
from __future__ import annotations

import os
import socket
import subprocess

import grok_leg
from speech_scrub import scrub_speech

PORT = int(os.environ.get("Z0LIVE_LOCAL_VOICE_PORT", "8656"))
URL = f"ws://127.0.0.1:{PORT}/v1/realtime"
MODEL = "liquid-asr+gemma4-e4b+liquid-tts"
# Refuse above this 1-min load per CPU (12 on the 18-core Studio), at macOS memory pressure warn (2) or worse,
# or with less free swap than this. Env overrides for tests and tuning.
MAX_LOAD_PER_CPU = float(os.environ.get("Z0LIVE_LOCAL_MAX_LOAD_PER_CPU", "0.67"))
MAX_PRESSURE = int(os.environ.get("Z0LIVE_LOCAL_MAX_PRESSURE", "1"))
MIN_SWAP_FREE_MB = float(os.environ.get("Z0LIVE_LOCAL_MIN_SWAP_FREE_MB", "256"))


def _sysctl(name: str) -> str:
    try:
        return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=1).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def host() -> dict:
    """Load per CPU, memory pressure level (1 normal, 2 warn, 4 critical; None off macOS) and free swap (MB)."""
    pressure = _sysctl("kern.memorystatus_vm_pressure_level")
    swap = _sysctl("vm.swapusage")  # "total = 8192.00M  used = 7371.19M  free = 820.81M  (encrypted)"
    free = None
    if "free = " in swap:
        raw = swap.split("free = ", 1)[1].split()[0]
        free = float(raw[:-1]) * (1024 if raw.endswith("G") else 1)
    return {"load_per_cpu": round(os.getloadavg()[0] / (os.cpu_count() or 1), 2),
            "pressure": int(pressure) if pressure.isdigit() else None, "swap_free_mb": free}


def serving(timeout: float = 0.2) -> bool:
    """The server opens its port only after warm-up, so a connect means ready."""
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=timeout):
            return True
    except OSError:
        return False


def admit() -> tuple[bool, str, dict]:
    """(admitted, reason, host facts) for a call that asked for the local engine."""
    facts = host()
    if facts["load_per_cpu"] > MAX_LOAD_PER_CPU:
        return False, "host_load", facts
    if facts["pressure"] is not None and facts["pressure"] > MAX_PRESSURE:
        return False, "memory_pressure", facts
    if facts["swap_free_mb"] is not None and facts["swap_free_mb"] < MIN_SWAP_FREE_MB:
        return False, "swap", facts
    if not serving():
        return False, "server_down", facts
    return True, "ok", facts


class LocalLeg(grok_leg.GrokLeg):
    url = URL

    async def headers(self) -> dict:
        return {}

    def session(self) -> dict:
        return {"instructions": self.persona}

    @property
    def model(self) -> str:
        return MODEL

    @property
    def voice(self) -> str:
        return "liquid"

    async def answer(self, did: str, turn_id=0):
        text = scrub_speech("".join(self.pending.pop(did, [])).replace('"Agent Final Message":\n\n', "", 1))
        await self.raw({"type": "conversation.item.create", "item": {
            "type": "function_call_output", "call_id": did, "output": text}}, turn_id=turn_id)
        await self.raw({"type": "response.create"})

