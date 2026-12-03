"""Replayed-turn end-to-end probe on the real GPT-Live path, without touching the running service.

Synthetic speech (macOS `say`, pre-rendered WAV/AIFF) -> a real mobile_live.Call imported from a release dir
(real gpt-live-1-codex over the Codex subscription) -> the call's own z0live trace in TRACE_OUT.
Host delegation is stubbed (no Hermes runs, no chat notes: the probe call has no phone token).

usage: RELEASE=<release>/voice-adapter python e2e_probe.py TRACE_OUT CALLS TURNS_PER_CALL UTTER_DIR
env:   PROBE_SESSION_PATCH='{"audio": {"input": {...}}}'  deep-merged into the signaling `session` (arm B)
"""
import asyncio
import json
import os
import sys
import time
from array import array
from fractions import Fraction
from pathlib import Path

REL = os.environ["RELEASE"]
sys.path.insert(0, REL)
os.chdir(REL)
import av  # noqa: E402
from aiohttp import ClientSession  # noqa: E402
from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription  # noqa: E402
import mobile_live as live  # noqa: E402

OUT, CALLS, TURNS, UDIR = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4])
OUT.mkdir(parents=True, exist_ok=True)
live.TRACE_DIR = OUT
PATCH = json.loads(os.environ.get("PROBE_SESSION_PATCH") or "{}")
log = open(OUT / "probe.log", "a")


def say(*a):
    print(*a, flush=True)
    print(*a, file=log, flush=True)


def merge(a, b):
    for k, v in b.items():
        a[k] = merge(a.get(k, {}), v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return a


_post = ClientSession.post


def post(self, url, *a, **kw):
    if url == live.SIGNALING and PATCH and isinstance(kw.get("json"), dict):
        merge(kw["json"]["session"], json.loads(json.dumps(PATCH)))
    return _post(self, url, *a, **kw)


ClientSession.post = post


async def host_delegate(self, did, request):  # no Hermes runs from a probe
    self.trace("probe.delegation_stubbed", did=did, request=(request or "")[:200])
    self.speak_for(did, "I can't check that from here.")


live.Call.host_delegate = host_delegate


def pcm_of(path):
    rs = av.AudioResampler(format="s16", layout="mono", rate=48000)
    parts = []
    with av.open(str(path)) as c:
        for f in c.decode(audio=0):
            parts += [bytes(o.planes[0])[:o.samples * 2] for o in rs.resample(f)]
    return b"".join(parts)


class Mic(AudioStreamTrack):
    def __init__(self):
        super().__init__()
        self.buf, self.i, self.t0, self.drained = b"", 0, None, asyncio.Event()

    def speak(self, pcm):
        self.buf, self.drained = pcm, asyncio.Event()

    async def recv(self):
        if self.t0 is None:
            self.t0 = time.monotonic()
        await asyncio.sleep(max(0, self.t0 + self.i / 48000 - time.monotonic()))
        chunk, self.buf = self.buf[:1920], self.buf[1920:]
        if not chunk and not self.drained.is_set():
            self.drained.set()
        fr = av.AudioFrame(format="s16", layout="mono", samples=960)
        fr.planes[0].update(chunk + bytes(1920 - len(chunk)))
        fr.sample_rate, fr.pts, fr.time_base = 48000, self.i, Fraction(1, 48000)
        self.i += 960
        return fr


async def one_call(n, utts):
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    pc.createDataChannel("oai-events")
    mic = Mic()
    loud = {"last": 0.0, "any": 0.0}

    @pc.on("track")
    def track(tr):
        async def drain():
            while True:
                try:
                    f = await tr.recv()
                except Exception:  # noqa: BLE001
                    return
                s = array("h", bytes(f.planes[0]))
                if s and max(map(abs, s)) > 500:
                    loud["last"] = loud["any"] = time.monotonic()
        asyncio.ensure_future(drain())

    pc.addTrack(mic)
    async with ClientSession() as http:
        m = live.Manager(http)
        call = live.Call(m, "tek")
        m.calls[call.id] = call
        try:
            await pc.setLocalDescription(await pc.createOffer())
            ans = await call.start(pc.localDescription.sdp, [])
            await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["transport"]["sdp"], type="answer"))
            await asyncio.sleep(4)
            for u in utts:
                mic.speak(pcm_of(u))
                await mic.drained.wait()
                end = time.monotonic()
                # wait for the reply to start (<= 12 s) and then to go quiet for 1.5 s
                while time.monotonic() - end < 12 and loud["any"] < end:
                    await asyncio.sleep(0.05)
                while loud["any"] >= end and time.monotonic() - loud["last"] < 1.5 and time.monotonic() - end < 25:
                    await asyncio.sleep(0.05)
                say(f"call {n} {u.name} reply_after={round(loud['any'] - end, 2) if loud['any'] >= end else None}")
                await asyncio.sleep(0.8)
        finally:
            await call.close("probe_done")
            await pc.close()


async def main():
    utts = sorted(UDIR.glob("u*.aiff"))
    say("patch", json.dumps(PATCH), "adapter_rev", live.ADAPTER_REV, "utterances", len(utts))
    k = 0
    for n in range(CALLS):
        batch = [utts[(k + j) % len(utts)] for j in range(TURNS)]
        k += TURNS
        try:
            await one_call(n, batch)
        except Exception as exc:  # noqa: BLE001
            say(f"call {n} failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(2)


asyncio.run(main())
