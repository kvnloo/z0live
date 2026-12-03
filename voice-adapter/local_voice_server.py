#!/usr/bin/env python3
"""The local voice engine (`z0live engine local`): an OpenAI-Realtime-shaped WebSocket on loopback.

local_leg.LocalLeg is GrokLeg pointed here with no auth, so the Call, lanes, brief and Hermes delegation run
unchanged. Each socket is one call: 24 kHz PCM16 in -> endpointer (energy + smart-turn v3 at 200 ms of silence)
-> Liquid ASR -> Gemma -> Liquid TTS (lead silence trimmed) -> 24 kHz PCM16 out. That is arm B2 of the
t_f8f0b79a A/B (p50 580 / p95 779 ms speech end -> first audio on 50 replayed turns).

Gemma has no tools: a reply of SKIP becomes an `ask_hermes` call carrying the caller's words, and the
answer that comes back as function_call_output is spoken verbatim.

The port opens only after every model answered a warm-up, so a TCP connect means ready (mobile_live's
admission check). GET /health reports the models and the host load.

usage: local_voice_server.py [--port 8656] [--liquid-dir DIR] [--gemma GGUF] [--llama-server BIN] [--threads N]
"""
import argparse
import asyncio
import base64
import json
import logging
import os
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path

import numpy as np
from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

import local_cascade as lc

LOG = logging.getLogger("z0live.local_voice")
PORT = int(os.environ.get("Z0LIVE_LOCAL_VOICE_PORT", "8656"))
RATE = 24000  # the Realtime leg's PCM rate (grok_leg.RATE_IN)
FRAME24, FRAME16 = 480, 320  # 20 ms
FILLER = "Let me check."
RULES = ("\n\nYou are the local voice model on this call. Reply in one short, complete spoken sentence. Answer "
         "greetings, small talk, general knowledge and reasoning yourself. For anything about the owner's data, "
         "files, screen, phone, sessions, live information, or any action, reply with only the word SKIP: the "
         "request then goes to Hermes, whose answer is read to him.")
NOTES_CHARS = 2000  # newest silent context kept in the prompt


def to16(pcm24: np.ndarray) -> np.ndarray:
    """24 kHz -> 16 kHz int16 by linear interpolation (one 20 ms frame at a time)."""
    x = np.arange(len(pcm24) * 2 // 3) * 1.5
    return np.interp(x, np.arange(len(pcm24)), pcm24).astype(np.int16)


class Session:
    """One call on one socket."""

    def __init__(self, ws, engine: "lc.Cascade", smart, args):
        self.ws, self.engine, self.args = ws, engine, args
        self.ep = lc.Endpointer("smart" if smart else "energy", args.probe_ms, args.step_ms, args.max_ms,
                                args.threshold, smart, self.trace)
        self.buf = np.zeros(0, np.int16)
        self.instructions, self.notes, self.history = "", [], []
        self.task: asyncio.Task | None = None
        self.utt = None  # the utterance the running task answers
        self.audible = True  # the running task already sent audio (so a new onset is a barge-in, not a fragment)
        self.queued: list[str] = []  # function_call_output texts waiting for response.create
        self.speaking = asyncio.Lock()  # one response's audio at a time
        self.speeches: set[asyncio.Task] = set()  # Hermes answers being read out
        self.n = 0

    def trace(self, ev, **fields):
        LOG.debug("%s %s", ev, fields)

    async def send(self, **event):
        if not self.ws.closed:
            await self.ws.send_str(json.dumps(event))

    def rid(self) -> str:
        self.n += 1
        return f"resp_local_{self.n}"

    async def on_event(self, ev: dict):
        ty = ev.get("type")
        if ty == "session.update":
            s = ev.get("session") or {}
            if isinstance(s.get("instructions"), str):
                self.instructions = s["instructions"]
            await self.send(type="session.updated", session={"model": self.args.model})
        elif ty == "input_audio_buffer.append":
            self.buf = np.concatenate([self.buf, np.frombuffer(base64.b64decode(ev.get("audio") or ""), "<i2")])
            while len(self.buf) >= FRAME24:
                frame, self.buf = self.buf[:FRAME24], self.buf[FRAME24:]
                await self.frame(to16(frame))
        elif ty == "conversation.item.create":
            item = ev.get("item") or {}
            if item.get("type") == "function_call_output":
                self.queued.append(str(item.get("output") or ""))
            elif item.get("type") == "message":
                text = "".join(c.get("text", "") for c in item.get("content") or [] if isinstance(c, dict))
                if text:
                    self.notes.append(text)
        elif ty == "response.create" and self.queued:
            text, self.queued = " ".join(t for t in self.queued if t.strip()), []
            if text.strip():
                task = asyncio.create_task(self.speak(text, self.rid()))
                self.speeches.add(task)
                task.add_done_callback(self.speeches.discard)

    async def frame(self, frame16: np.ndarray):
        utt = self.ep.feed(frame16)
        if self.ep.onset:
            if self.task is not None and not self.task.done():
                self.task.cancel()
                if not self.audible:  # a false endpoint: answer the fragment together with what follows
                    self.ep.active = [self.utt] + self.ep.active
            for task in list(self.speeches):  # barge-in: stop reading out
                task.cancel()
            await self.send(type="input_audio_buffer.speech_started")
        if utt is not None:
            await self.send(type="input_audio_buffer.speech_stopped")
            await self.send(type="input_audio_buffer.committed")
            self.utt, self.audible = utt, False
            self.task = asyncio.create_task(self.respond(utt))

    def system(self) -> str:
        notes, kept = "", 0
        for note in reversed(self.notes):
            if kept + len(note) > NOTES_CHARS:
                break
            notes, kept = note + "\n" + notes, kept + len(note)
        self.notes = self.notes[-20:]
        return self.instructions + RULES + ("\n\nContext notes:\n" + notes if notes else "")

    async def respond(self, utt):
        rid = self.rid()
        try:
            text = await self.engine.asr(utt)
            if not text:
                return
            reply = "".join([t async for t in self.engine.reply(self.history, text, self.system())]).strip()
            await self.send(type="conversation.item.input_audio_transcription.completed", transcript=text)
            if not reply or re.search(r"\bSKIP\b", reply):
                await self.send(type="response.function_call_arguments.done", name="ask_hermes",
                                call_id=f"call_local_{self.n}", arguments=json.dumps({"request": text}))
                reply = FILLER
            self.history += [lc.message("user", text), lc.message("assistant", reply)]
            await self.speak(reply, rid)
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - one failed turn must not end the call
            LOG.warning("turn failed: %s: %s", type(exc).__name__, exc)
            await self.send(type="error", error={"message": f"local voice turn failed: {type(exc).__name__}"})

    async def speak(self, text: str, rid: str):
        async with self.speaking:
            await self.send(type="response.created", response={"id": rid})
            await self.send(type="response.output_audio_transcript.delta", response_id=rid, delta=text)
            async for pcm48 in self.engine.tts(text):
                self.audible = True
                await self.send(type="response.output_audio.delta", response_id=rid,
                                delta=base64.b64encode(pcm48[::2].astype("<i2").tobytes()).decode())
            await self.send(type="response.output_audio_transcript.done", response_id=rid, transcript=text)
            await self.send(type="response.done", response={"id": rid})


def host_load() -> dict:
    return {"load1": round(os.getloadavg()[0], 2), "cpus": os.cpu_count()}


async def serve(args):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    smart = None
    if args.endpoint == "smart":
        smart = lc.SmartTurn(args.smart_turn)
        smart(np.zeros(lc.ASR_RATE, np.float32))
    models = args.liquid_dir.expanduser().resolve()
    liquid = models / lc.RUNNER / lc.RUNNER / "llama-liquid-audio-server"
    threads = ["-t", str(args.threads)] if args.threads else []
    largs = [*threads, "-c", "2048", "-ngl", "all", "-s", "42", "-m", models / lc.LIQUID,
             "-mm", models / ("mmproj-" + lc.LIQUID), "-mv", models / ("vocoder-" + lc.LIQUID),
             "--tts-speaker-file", models / ("tokenizer-" + lc.LIQUID)]
    logs = args.log_dir.expanduser()
    logs.mkdir(parents=True, exist_ok=True)
    async with ClientSession(timeout=ClientTimeout(total=60), trust_env=False) as http, AsyncExitStack() as stack:
        asr = await stack.enter_async_context(lc.server(liquid, largs, logs / "asr.log", "Server ready at {url}"))
        tts = await stack.enter_async_context(lc.server(liquid, largs, logs / "tts.log", "Server ready at {url}"))
        gemma = await stack.enter_async_context(lc.server(args.llama_server, [
            *threads, "-m", args.gemma.expanduser().resolve(strict=True), "-c", "8192", "-ngl", "99", "-np", "1",
            "--jinja", "--no-webui", "--reasoning", "off", "--cache-prompt"], logs / "gemma.log", "listening on {url}"))
        engine = lc.Cascade(http, asr, tts, gemma, argparse.Namespace(trim_lead=True))
        t = time.monotonic()
        warm = np.concatenate([p async for p in engine.tts("What is the capital of France?")])
        heard = await engine.asr(lc.decimate(warm[: len(warm) // 3 * 3]))
        said = "".join([t async for t in engine.reply([], heard)])
        LOG.info("warm-up %.1fs: heard %r said %r", time.monotonic() - t, heard, said)
        if not heard or not said:
            raise SystemExit("local voice warm-up failed (empty ASR or reply)")
        state = {"calls": 0, "open": 0, "started": time.time()}

        async def health(_request):
            return web.json_response({"ok": True, "model": args.model, **state, **host_load()})

        async def realtime(request):
            ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024, heartbeat=20)
            await ws.prepare(request)
            state["calls"] += 1
            state["open"] += 1
            session = Session(ws, engine, smart, args)
            LOG.info("call opened (%s open)", state["open"])
            try:
                async for msg in ws:
                    if msg.type == WSMsgType.TEXT:
                        await session.on_event(json.loads(msg.data))
                    elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
            finally:
                if session.task:
                    session.task.cancel()
                state["open"] -= 1
                LOG.info("call closed (%s open)", state["open"])
            return ws

        app = web.Application()
        app.router.add_get("/health", health)
        app.router.add_get("/v1/realtime", realtime)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", args.port).start()
        LOG.info("local voice serving ws://127.0.0.1:%s/v1/realtime", args.port)
        await asyncio.Event().wait()


def parse(argv=None):
    z0 = Path.home() / ".local/share/z0live"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--model", default="liquid-asr+gemma4-e4b+liquid-tts")
    ap.add_argument("--endpoint", choices=("energy", "smart"), default="smart")
    ap.add_argument("--probe-ms", type=int, default=200)
    ap.add_argument("--step-ms", type=int, default=200)
    ap.add_argument("--max-ms", type=int, default=1000)
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--threads", type=int, default=2, help="CPU threads per model server (the models run on Metal)")
    ap.add_argument("--smart-turn", type=Path, default=lc.SMART_TURN)
    ap.add_argument("--liquid-dir", type=Path, default=z0 / "models/lfm25-audio")
    ap.add_argument("--gemma", type=Path, default=z0 / "models/gemma4-e4b.gguf")
    ap.add_argument("--llama-server", type=Path, default=Path(os.environ.get(
        "LLAMA_SERVER", Path.home() / ".local/opt/llama.cpp/b12527/llama-b12527/llama-server")))
    ap.add_argument("--log-dir", type=Path, default=Path.home() / "Library/Logs/z0live/local-voice")
    return ap.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(serve(parse()))
