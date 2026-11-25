#!/usr/bin/env python3
"""Replay one recorded call ask and dump the exact context the voice lanes would get for it (N160 check).

    .venv/bin/python bench/lane_context_replay.py <voice-trace.jsonl> <delegation-id> [--tv http://127.0.0.1:8793]

Feeds the trace's provider events through the real Protocol up to that delegation.start (so the call's finished turns
are what the live adapter had), then runs the real Call.tier_lanes and Call.ttft_lane with the model calls stubbed: every
system prompt the fast/medium/slow tiers would receive and the warm fast lane's ask text are printed. The TV block is
read live from serve.py (read-only GETs), i.e. what the TV shows now, not at the recorded time. No model is called,
nothing is spoken, nothing is written. Exit 1 when a prompt lacks the TV block or the call's last turns.
"""
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("HERMES_VOICE_ENGINE", "gpt-live")
import mobile_live as live  # noqa: E402
import tiers  # noqa: E402


class Call:
    tier_lanes, say_first, tv_now, recent_block, ttft_lane = (live.Call.tier_lanes, live.Call.say_first,
                                                              live.Call.tv_now, live.Call.recent_block,
                                                              live.Call.ttft_lane)

    def __init__(self, protocol):
        self.closed, self.context_text, self.counts, self.spoke, self.events = False, "", Counter(), [], []
        self.protocol, self.latest_did, self.haiku = protocol, "replay", None
        self.manager = type("M", (), {"http": None})()

    def speak_for(self, did, text, lane=False):
        self.spoke.append(text)

    def trace(self, ev, **kw):
        self.events.append((ev, kw))

    async def groq(self, system, user, max_tokens=120):
        return ""


async def main(argv):
    trace, did = Path(argv[0]), argv[1]
    if "--tv" in argv:
        live.TV_BASE = argv[argv.index("--tv") + 1]
    proto, request = live.Protocol(), None
    for raw in trace.open("rb"):
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if e.get("ev") == "delegation.start" and e.get("did") == did:
            request = e["request"]
            break
        if e.get("ev") == "rx" and e.get("src") == "provider" and isinstance(e.get("event"), dict):
            try:
                proto.from_provider(e["event"])
            except Exception:  # noqa: BLE001 - a replay keeps going past one odd event
                pass
    if request is None:
        print("no delegation.start", did, "in", trace)
        return 1
    systems, asks = [], []

    async def ask(http, binding, system, user, timeout):
        systems.append((binding["model"], system, user))
        return {"text": "SKIP", "first_s": 0.0, "total_s": 0.0}

    class Haiku:
        async def ask(self, text, timeout=8):
            asks.append(text)
            return ""

    call = Call(proto)
    with mock.patch.object(tiers, "ask", ask):
        await call.tier_lanes("replay", request)
        call.haiku = Haiku()
        await call.ttft_lane("replay", request)
    turns = list(proto.exchanges)
    print(f"request: {request!r}\nturns kept: {len(turns)} (CALL_TURNS={live.CALL_TURNS})\n")
    bad = 0
    for model, system, user in systems[:1] + [(None, asks[0], None)] if asks else systems[:1]:
        label = f"tier system prompt ({model})" if model else "warm fast lane (Haiku) ask"
        has_tv = "On the TV now" in system
        has_turns = f"last {len(turns)} turns" in system and all(t[:50] in system for _, t in turns)
        bad += not (has_tv and has_turns)
        print(f"===== {label}: tv_state={has_tv} recent_turns={has_turns} =====\n{system}\n")
    print(f"tiers prompted: {len(systems)}; all carry the TV block: {all('On the TV now' in s for _, s, _ in systems)}")
    print("lanes.context:", [kw for ev, kw in call.events if ev == "lanes.context"])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
