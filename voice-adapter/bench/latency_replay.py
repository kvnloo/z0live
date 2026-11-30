"""Offline lane answer and primary voice output probes for latency_gate.py."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from av import AudioFrame
from lane_replay import load_cases

LANE_COST = 0.05
HERMES_COST = 6.0
PROVIDER_COST = 0.04
ENDPOINT_COST = 0.06
REPLY_DEADLINE = 1.0
FIRST_ANSWERS = {"delegation.first_sentence", "lanes.card_spoken", "delegation.done"}


async def lane_answer(live, call, case, state: Path, events):
    request, did = case["request"], "bench-delegation"
    call.protocol.exchanges.extend(case["exchanges"])
    call.context_text = case["brief"]
    call.protocol.seen.append(did)
    call.live_records = False

    async def hermes(_did, _request):
        # Model a request that the conductor can answer while the stub Hermes runs. A Hermes-owned
        # request suppresses its lane cards by design and would only benchmark the fallback.
        call.background_asks.pop(live.lane_cards.request_key(request), None)
        await asyncio.sleep(HERMES_COST)
        return case["reference"]

    call.ask_hermes = hermes
    state.write_text('{"asks": []}')

    async def conductor():
        while not any(e.get("ev") == "delegation.start" and e.get("did") == did for e in events()):
            await asyncio.sleep(0.005)
        await asyncio.sleep(LANE_COST)
        card = {"summary": case["reference"], "verified": True}
        lane = {"id": "bench-lane", "model": "bench", "state": "done", "card": card}
        state.write_text(json.dumps({"asks": [{"id": "bench-ask", "call": live.lane_cards.call_key(call.id),
                                               "text": request, "lanes": [lane]}]}))

    tasks = [asyncio.create_task(call.host_delegate(did, request)), asyncio.create_task(conductor())]
    try:
        while True:
            start = None
            for row in events():
                if row.get("did") != did:
                    continue
                if row["ev"] == "delegation.start":
                    start = row["t"]
                elif row["ev"] in FIRST_ANSWERS and start is not None:
                    if row.get("closed") or not any(row.get(k) for k in ("answer", "text", "sentence")):
                        raise RuntimeError("empty or closed delegation answer")
                    return row["t"] - start
                elif row["ev"] in ("delegation.failed", "delegation.refused"):
                    raise RuntimeError(f"{row['ev']}: {row.get('detail', '')}")
            for task in tasks:
                if task.done():
                    task.result()
            await asyncio.sleep(0.01)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def turn_to_audio(live, call, events):
    said = "Good morning, how are you today?"

    def frame(loud):
        audio = AudioFrame(format="s16", layout="mono", samples=960)
        audio.sample_rate = 48000
        audio.planes[0].update((b"\x00\x10" if loud else b"\x00\x00") * audio.samples)
        return audio

    class Mic:
        loud = True

        async def recv(self):
            return frame(self.loud)

    class Provider:
        async def recv(self):
            await asyncio.sleep(PROVIDER_COST)
            call.message(json.dumps({"type": "turn.created", "turn": {"id": "a", "role": "assistant"}}), True)
            return frame(True)

    mic = Mic()
    input_ = live.AudioBridge(mic, call, "input")
    output = live.AudioBridge(Provider(), call, "output")
    try:
        voiced = await input_.recv()
        mic.loud = False
        speech_end = time.monotonic()
        try:
            async with asyncio.timeout_at(asyncio.get_running_loop().time() + REPLY_DEADLINE):
                quiet = await input_.recv()
                if not any(bytes(voiced.planes[0])):
                    return None, None
                if any(bytes(quiet.planes[0])):
                    raise RuntimeError("Expected a silent input frame after speech")
                await asyncio.sleep(ENDPOINT_COST)
                turn = {"type": "turn.done", "turn": {"id": "u", "role": "user", "transcript": said}}
                turn_done = time.monotonic()
                call.message(json.dumps(turn), True)
                while True:
                    heard = await output.recv()
                    now = time.monotonic()
                    if now - speech_end >= REPLY_DEADLINE:
                        return None, None
                    if any(bytes(heard.planes[0])) and any(
                        e.get("ev") == "audio.on" and e.get("dir") == "output" for e in events()
                    ):
                        return now - turn_done - PROVIDER_COST, now - speech_end
        except TimeoutError:
            return None, None
    finally:
        input_.stop()
        output.stop()


async def replay(live, group, calls, work, trace_events):
    state = work / "state.json"
    cases = []
    if group == "lanes":
        cases = [c for c in load_cases() if c["label"] == "A"]
        live.tiers.load = lambda: {}  # no real tier model calls; the synthetic conductor publishes the lane card
        live.tiers.CONDUCTOR_STATE = state
    samples = []
    for i in range(calls):
        call = live.Call(live.Manager(None), profile="bench")
        events = lambda: trace_events(live.TRACE_DIR, call.id)
        try:
            probe = (lane_answer(live, call, cases[i % len(cases)], state, events)
                     if group == "lanes" else turn_to_audio(live, call, events))
            value = await asyncio.wait_for(probe, timeout=12)
            samples.append((value,) if group == "lanes" else value)
        finally:
            await call.close("bench")
    return samples
