"""Voice previews: one sentence in a candidate GPT-Live voice, rendered once to a WAV, played into the call.

A Realtime session cannot change voice, so a preview is its own short subscription session in the candidate voice
(the same transport the guest leg uses). It is asked to say one sentence as an Agent Final Message; its output track
is recorded to 48 kHz mono PCM16 and cached per voice (voice_prefs.preview_file). On a call, PreviewOverlay swaps
the phone's output frames for the preview PCM while it plays, the way guest_voice.FloorSwitch does for Grok.

CLI (renders and prints a receipt; uses the host Codex login, one short session per voice):
    python3 voice_preview.py cove [--force]
"""
from __future__ import annotations

import asyncio
from fractions import Fraction
import json
from pathlib import Path
import re
import tempfile
import time
import wave

import av
from aiortc import MediaStreamTrack
from aiortc.mediastreams import MediaStreamError

import voice_prefs

RATE = 48000
FRAME = 960  # 20 ms
QUIET_S = 0.9  # the voice is done once it has been this quiet after speaking
TIMEOUT_S = 30.0

LEVEL = 500  # abs sample above this counts as speech


class Silence(MediaStreamTrack):
    """The preview session's microphone: paced 20 ms frames of silence (nobody talks to it)."""
    kind = "audio"

    def __init__(self):
        super().__init__()
        self.index = 0
        self.started = None

    async def recv(self):
        if self.started is None:
            self.started = time.monotonic()
        await asyncio.sleep(max(0.0, self.started + self.index / RATE - time.monotonic()))
        frame = av.AudioFrame(format="s16", layout="mono", samples=FRAME)
        frame.planes[0].update(bytes(FRAME * 2))
        frame.sample_rate, frame.pts, frame.time_base = RATE, self.index, Fraction(1, RATE)
        self.index += FRAME
        return frame


def speakable(text: str) -> dict:
    """The provider event that makes GPT-Live say `text` (Protocol.from_mobile's session-level speakable append)."""
    return {"type": "session.context.append", "channel": "speakable",
            "content": [{"type": "input_text", "text": '"Agent Final Message":\n\n' + text}]}


def write_wav(path: Path, pcm: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            with wave.open(out.file, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes(pcm)
            out.flush()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def read_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise ValueError("preview WAV must be 48 kHz mono PCM16")
        return w.readframes(w.getnframes())


def trim(pcm: bytes, pad_ms: int = 120) -> bytes:
    """Drop leading/trailing silence (keeps a short pad)."""
    import numpy as np
    samples = np.frombuffer(pcm, dtype="<i2")
    loud = np.flatnonzero(np.abs(samples.astype(np.int32)) > LEVEL)
    if not len(loud):
        return b""
    pad = RATE * pad_ms // 1000
    return samples[max(0, loud[0] - pad):min(len(samples), loud[-1] + pad)].tobytes()


async def render(http, start_subscription, voice: str, sentence: str, out: Path, trace=lambda *a, **k: None) -> dict:
    """Open one subscription session in `voice`, have it say `sentence`, record its audio to `out`. Returns a receipt.

    `start_subscription` is mobile_live.start_subscription (passed in to avoid an import cycle)."""
    from subscription_leg import SubscriptionLeg
    if voice not in voice_prefs.VOICES["gpt-live"]:
        raise ValueError("not a GPT-Live voice: " + voice)
    events: list[str] = []
    transcript: list[str] = []
    pcm = bytearray()
    spoke_at = [None]
    loud_at = [0.0]
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    tasks = []

    def on_event(raw):
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            return
        kind = event.get("type", "")
        events.append(kind)
        if kind == "output_transcript.added":
            transcript.append(str((event.get("item") or {}).get("text") or ""))

    def on_track(track):
        async def drain():
            import numpy as np
            try:
                while True:
                    frame = await track.recv()
                    for out_frame in resampler.resample(frame):
                        chunk = bytes(out_frame.planes[0])[:out_frame.samples * 2]
                        pcm.extend(chunk)
                        if np.abs(np.frombuffer(chunk, dtype="<i2").astype(np.int32)).max(initial=0) > LEVEL:
                            loud_at[0] = time.monotonic()
                            spoke_at[0] = spoke_at[0] or loud_at[0]
            except MediaStreamError:
                pass
        tasks.append(asyncio.create_task(drain()))

    failed = []
    leg = SubscriptionLeg(trace, on_event, failed.append, on_track, active=True)
    leg.attach(Silence())
    began = time.monotonic()
    try:
        await start_subscription(http, leg.peer, "You read one line aloud, exactly as written, then stop.", voice, trace)
        await asyncio.wait_for(leg.ready.wait(), 10)
        sent_at = time.monotonic()
        line = json.dumps(speakable(f"Say exactly this, nothing else: {sentence}"))
        leg.channel.send(line)
        while time.monotonic() - sent_at < TIMEOUT_S and not failed:
            await asyncio.sleep(0.05)
            if spoke_at[0] and transcript and time.monotonic() - loud_at[0] > QUIET_S:
                break
        if not spoke_at[0]:
            seen = {k: events.count(k) for k in dict.fromkeys(events)}
            raise RuntimeError(f"the preview session produced no speech (events {seen}, failed {failed}, "
                               f"transcript {''.join(transcript)[:120]!r}, pcm {len(pcm)} bytes)")
    finally:
        await leg.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    clip = trim(bytes(pcm))
    if not clip:
        raise RuntimeError("the preview recording was silent")
    spoken = "".join(transcript).strip()
    if re.findall(r"\w+", spoken.lower()) != re.findall(r"\w+", sentence.lower()):
        raise RuntimeError("the provider did not read the preview sentence verbatim")
    write_wav(out, clip)
    return {"voice": voice, "path": str(out), "seconds": round(len(clip) / 2 / RATE, 2),
            "first_speech_s": round(spoke_at[0] - sent_at, 2), "elapsed_s": round(time.monotonic() - began, 2),
            "transcript": spoken, "events": len(events)}


async def ensure(http, start_subscription, voice: str, *, force=False, trace=lambda *a, **k: None) -> Path:
    """The cached preview WAV for this GPT-Live voice, rendering it first when missing."""
    out = voice_prefs.preview_file("gpt-live", voice)
    if force or not out.exists() or out.stat().st_size < RATE:  # < 0.5 s is a broken render
        await render(http, start_subscription, voice, voice_prefs.preview_sentence(voice), out, trace)
    return out


class PreviewOverlay(MediaStreamTrack):
    """The phone's output: the primary's frames, or preview PCM while a preview plays (paced by the primary's clock)."""
    kind = "audio"

    def __init__(self, source, trace=lambda *a, **k: None):
        super().__init__()
        self.source, self.trace = source, trace
        self.pcm = b""
        self.pos = 0

    @property
    def playing(self) -> bool:
        return self.pos < len(self.pcm)

    def play(self, pcm: bytes) -> None:
        self.pcm, self.pos = pcm, 0
        self.trace("voice.preview_play", seconds=round(len(pcm) / 2 / RATE, 2))

    def cancel(self):
        self.pcm, self.pos = b"", 0

    def stop(self):
        self.source.stop()
        super().stop()

    async def recv(self):
        return self.overlay(await self.source.recv())

    def overlay(self, frame):
        if not self.playing:
            return frame
        import guest_voice
        n = frame.samples * 2
        chunk = self.pcm[self.pos:self.pos + n]
        self.pos += n
        if frame.sample_rate != RATE:  # the phone leg is 48 kHz; anything else is not ours to overwrite
            self.pos = len(self.pcm)
            return frame
        return guest_voice.shaped(chunk + bytes(n - len(chunk)), frame)


async def _main(argv):
    import argparse
    from aiohttp import ClientSession
    import mobile_live
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("voice", choices=sorted(voice_prefs.VOICES["gpt-live"]) + ["all"])
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    voices = sorted(voice_prefs.VOICES["gpt-live"]) if args.voice == "all" else [args.voice]
    receipts = []
    async with ClientSession() as http:
        for name in voices:
            out = args.out if args.out and len(voices) == 1 else voice_prefs.preview_file("gpt-live", name)
            try:
                if args.out or args.force or not out.exists():
                    receipts.append(await render(http, mobile_live.start_subscription, name,
                                                 voice_prefs.preview_sentence(name), out))
                else:
                    receipts.append({"voice": name, "path": str(out), "cached": True})
            except Exception as exc:
                receipts.append({"voice": name, "error": str(exc)[:300]})
    print(json.dumps(receipts[0] if len(receipts) == 1 else receipts, indent=1))
    return int(any("error" in receipt for receipt in receipts))


if __name__ == "__main__":
    import sys
    raise SystemExit(asyncio.run(_main(sys.argv[1:])))
