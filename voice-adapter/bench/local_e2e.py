#!/usr/bin/env python3
"""Local-endpointing voice engine A/B arm: the same replayed turns as e2e_probe.py, answered by a local cascade.

Mic (paced 20 ms frames, 48 kHz) -> endpointer (energy, optionally smart-turn v3) -> Liquid ASR -> Gemma ->
Liquid TTS -> paced 20 ms output frames. Off the live call path: private loopback model servers, no WebRTC, no phone.

The run writes one z0live-format JSONL trace per call (`call.created`, input/output `audio.on`/`audio.off` from the
same Level rule as mobile_live, provider-shaped `rx` rows), so `e2e_stages.py` measures both arms the same way:
  turn.done(user)          = the endpointer's commit
  turn.created(assistant)  = the adapter decides to answer (immediately after commit)
  input_transcript.added   = ASR final
  output_transcript.added  = Gemma's first token
  tts.first_pcm            = first PCM chunk from TTS (may be silent)
  output audio.on          = first audible 20 ms frame handed to the phone side (peak >= LEVEL_ON)

usage: local_e2e.py OUT_DIR CALLS TURNS UTTER_DIR [--endpoint energy|smart] [--probe-ms N] [--max-ms N] ...
"""
import argparse
import asyncio
import json
import os
import re
import socket
import sys
import time
from collections import deque
from contextlib import AsyncExitStack, aclosing
from pathlib import Path

import av
import numpy as np
from aiohttp import ClientSession, ClientTimeout

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from local_cascade import (CLAUSE, DEFER, LIQUID, RUNNER, Cascade as Engine, Endpointer, SmartTurn,  # noqa: E402
                           decimate, server)

RATE, ASR_RATE, FRAME = 48000, 16000, 960  # 20 ms frames
LEVEL_ON = 800            # mobile_live.LEVEL_ON: s16 peak that counts as sound
LEVEL_OFF_SECONDS = 0.3   # mobile_live.LEVEL_OFF_SECONDS
SMART_TURN = Path(os.environ.get('SMART_TURN_ONNX', '/Volumes/storage/agents/poteto/z0live-e2e/models/'
                                                    'smart-turn-v3.2-cpu.onnx'))


class Trace:
    """mobile_live-shaped JSONL: {"t", "wall", "ev", ...} with t on the monotonic clock from call start."""
    def __init__(self, path):
        self.t0, self.f = time.monotonic(), open(path, 'w')

    def __call__(self, ev, **fields):
        now = time.monotonic()
        self.f.write(json.dumps({'t': round(now - self.t0, 3), 'wall': round(time.time(), 3), 'ev': ev, **fields},
                                ensure_ascii=False) + '\n')
        self.f.flush()

    def rx(self, kind, **event):
        self('rx', src='provider', type=kind, event={'type': kind, **event})

    def close(self):
        self.f.close()


class Level:
    """mobile_live.Level on int16 frames: sound on/off spans from frame peaks (test_local_e2e pins the equivalence)."""
    def __init__(self, trace, direction):
        self.trace, self.direction, self.on, self.quiet, self.peak = trace, direction, None, 0.0, 0

    def frame(self, pcm, now):
        peak = max(int(pcm.max()), -int(pcm.min())) if pcm.size else 0
        if peak >= LEVEL_ON:
            self.quiet = 0.0
            self.peak = max(self.peak, peak)
            if self.on is None:
                self.on = now
                self.trace('audio.on', dir=self.direction, peak=peak, muted=False, speaker=None)
        elif self.on is not None:
            self.quiet = self.quiet or now
            if now - self.quiet >= LEVEL_OFF_SECONDS:
                self.trace('audio.off', dir=self.direction, at=round(self.quiet - self.trace.t0, 3),
                           span=round(self.quiet - self.on, 3), peak=self.peak)
                self.on, self.quiet, self.peak = None, 0.0, 0
        return peak >= LEVEL_ON


def pcm_of(path):
    rs = av.AudioResampler(format='s16', layout='mono', rate=RATE)
    parts = []
    with av.open(str(path)) as c:
        for f in c.decode(audio=0):
            parts += [np.frombuffer(bytes(o.planes[0]), np.int16)[:o.samples] for o in rs.resample(f)]
    return np.concatenate(parts)


class Call:
    def __init__(self, engine, trace, args):
        self.engine, self.trace, self.args = engine, trace, args
        self.mic, self.out = np.zeros(0, np.int16), deque()
        self.lvl_in, self.lvl_out = Level(trace, 'input'), Level(trace, 'output')
        smart = SMART if args.endpoint == 'smart' else None
        self.ep = Endpointer(args.endpoint, args.probe_ms, args.step_ms, args.max_ms, args.threshold, smart, trace)
        self.history, self.tasks, self.loud_any, self.loud_last, self.premature = [], [], 0.0, 0.0, 0
        self.drained, self.lag = asyncio.Event(), 0.0
        self.task, self.utt, self.answered = None, None, True  # answered: this commit's reply became audible

    def speak(self, pcm):
        self.mic, self.drained = pcm, asyncio.Event()

    async def mic_loop(self):
        t0, i = time.monotonic(), 0
        while True:
            i += 1
            await asyncio.sleep(max(0, t0 + i * FRAME / RATE - time.monotonic()))
            frame, self.mic = self.mic[:FRAME], self.mic[FRAME:]
            if len(frame) < FRAME:
                if not len(frame):
                    self.drained.set()
                frame = np.pad(frame, (0, FRAME - len(frame)))
            now = BEAT[0] = time.monotonic()
            late = now - (t0 + i * FRAME / RATE)
            if late > 0.06:
                self.trace('mic.late', ms=round(late * 1000, 1), frame=i)
            self.lag = max(self.lag, late)
            self.lvl_in.frame(frame, now)
            utt = self.ep.feed(decimate(frame))
            if self.ep.onset and not self.answered and self.task is not None:
                # the caller kept talking before the last commit's reply was heard: drop that reply and
                # transcribe the fragment together with what follows (a false endpoint costs a restart)
                self.task.cancel()
                self.out.clear()
                self.ep.active = [self.utt] + self.ep.active
                self.trace('endpoint.resumed')
            if utt is not None:
                rest = self.mic[np.abs(self.mic.astype(np.int32)) >= LEVEL_ON]
                if rest.size:  # committed while the speaker still had speech left: a false endpoint
                    self.premature += 1
                    self.trace('endpoint.premature', left_ms=round(len(self.mic) / RATE * 1000))
                self.trace.rx('turn.done', turn={'role': 'user', 'transcript': ''})
                self.trace.rx('turn.created', turn={'role': 'assistant'})
                self.utt, self.answered = utt, False
                self.task = asyncio.create_task(self.answer(utt))
                self.tasks.append(self.task)

    async def out_loop(self):
        t0, i, buf = time.monotonic(), 0, np.zeros(0, np.int16)
        while True:
            i += 1
            await asyncio.sleep(max(0, t0 + i * FRAME / RATE - time.monotonic()))
            while len(buf) < FRAME and self.out:
                buf = np.concatenate([buf, self.out.popleft()])
            frame, buf = buf[:FRAME], buf[FRAME:]
            frame = np.pad(frame, (0, FRAME - len(frame)))
            now = time.monotonic()
            self.lvl_out.frame(frame, now)
            if frame.size and np.abs(frame.astype(np.int32)).max() > 500:
                self.loud_last = self.loud_any = now
                self.answered = True

    async def answer(self, utt):
        e, tr = self.engine, self.trace
        try:
            text = await e.asr(utt)
            tr.rx('input_transcript.added', item={'text': text})
            if not text:
                tr('local.empty_asr')
                return
            reply, said, pending = [], [], ''
            first = True
            async for tok in e.reply(self.history, text):
                if first:
                    tr.rx('output_transcript.added', item={'text': tok})
                    first = False
                reply.append(tok)
                pending += tok
                if self.args.stream_tts:
                    m = None
                    for m in CLAUSE.finditer(pending):
                        pass
                    if m and len(pending[:m.end()].split()) >= self.args.min_words and not re.search(
                            r'\bSKIP\b', ''.join(reply)):
                        said.append(pending[:m.end()].strip())
                        pending = pending[m.end():]
                        await self.say(said[-1])
            full = ''.join(reply).strip()
            if re.search(r'\bSKIP\b', full):
                said, pending = [DEFER], ''
                await self.say(DEFER)
            elif pending.strip():
                said.append(pending.strip())
                await self.say(said[-1])
            tr.rx('turn.done', turn={'role': 'assistant', 'transcript': full})
            self.history += [message('user', text), message('assistant', ' '.join(said))]
        except asyncio.CancelledError:
            tr('local.cancelled')
        except Exception as exc:  # noqa: BLE001 - one failed turn must not end the replay
            tr('local.error', error=f'{type(exc).__name__}: {exc}'[:300])

    async def say(self, text):
        first = True
        async for pcm in self.engine.tts(text):
            if first:
                self.trace('tts.first_pcm', chars=len(text))
                first = False
            self.out.append(pcm)


SMART = None
BEAT = [0.0]  # monotonic time of the last mic frame, for the stall watchdog
PCM = {}  # utterance path -> 48 kHz int16, decoded before any call so decoding never stalls the paced loops


async def one_call(engine, n, utts, out, args, log):
    trace = Trace(out / f'{time.strftime("%H%M%S")}-local-{args.label}-{n:02d}.jsonl')
    trace('call.created', engine='local', model=args.stack or f'liquid-asr+gemma4-e4b+liquid-tts/{args.endpoint}',
          rev=args.rev, endpoint=args.endpoint, probe_ms=args.probe_ms, max_ms=args.max_ms,
          threshold=args.threshold, stream_tts=args.stream_tts, trim_lead=args.trim_lead, threads=args.threads,
          load=os.getloadavg()[0])
    call = Call(engine, trace, args)
    loops = [asyncio.create_task(call.mic_loop()), asyncio.create_task(call.out_loop())]
    try:
        await asyncio.sleep(4)
        for u in utts:
            call.speak(PCM[u])
            await call.drained.wait()
            end = time.monotonic()
            while time.monotonic() - end < 12 and call.loud_any < end:
                await asyncio.sleep(0.05)
            while call.loud_any >= end and time.monotonic() - call.loud_last < 1.5 and time.monotonic() - end < 25:
                await asyncio.sleep(0.05)
            log(f'call {n} {u.name} reply_after='
                f'{round(call.loud_any - end, 2) if call.loud_any >= end else None}')
            await asyncio.sleep(0.8)
        await asyncio.gather(*call.tasks, return_exceptions=True)
    finally:
        for t in loops:
            t.cancel()
        trace('call.closed', premature=call.premature, mic_lag_ms=round(call.lag * 1000, 1))
        log(f'call {n} premature={call.premature} mic_lag_ms={round(call.lag * 1000, 1)}')
        trace.close()
    return call.premature


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


async def main(args):
    global SMART
    if os.environ.get('LOCAL_E2E_STALL_DUMP'):  # print the main thread's stack whenever the mic loop is late
        import threading
        import traceback
        main_id = threading.main_thread().ident

        def watch():
            seen = 0.0
            while True:
                time.sleep(0.01)
                beat = BEAT[0]
                if beat and time.monotonic() - beat > 0.06 and beat != seen:
                    seen = beat
                    stack = ''.join(traceback.format_stack(sys._current_frames()[main_id])[-6:])
                    print(f'STALL {round((time.monotonic() - beat) * 1000)}ms\n{stack}', flush=True)
        threading.Thread(target=watch, daemon=True).start()
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    logf = open(out / 'probe.log', 'a')

    def log(*a):
        print(*a, flush=True)
        print(*a, file=logf, flush=True)

    if args.endpoint == 'smart':
        SMART = SmartTurn(SMART_TURN)
        SMART(np.zeros(ASR_RATE, np.float32))
    async with ClientSession(timeout=ClientTimeout(total=60), trust_env=False) as http, AsyncExitStack() as stack:
        if args.stack:
            import climb_slots
            engine = await stack.enter_async_context(climb_slots.build(args.stack, http, args, out))
        else:
            models = args.liquid_dir.expanduser().resolve()
            liquid = models / RUNNER / RUNNER / 'llama-liquid-audio-server'
            threads = ['-t', str(args.threads)] if args.threads else []
            largs = [*threads, '-c', '2048', '-ngl', 'all', '-s', '42', '-m', models / LIQUID, '-mm',
                     models / ('mmproj-' + LIQUID), '-mv', models / ('vocoder-' + LIQUID),
                     '--tts-speaker-file', models / ('tokenizer-' + LIQUID)]
            asr = await stack.enter_async_context(server(liquid, largs, out / 'asr.log', 'Server ready at {url}'))
            tts = await stack.enter_async_context(server(liquid, largs, out / 'tts.log', 'Server ready at {url}'))
            gemma = await stack.enter_async_context(server(args.llama_server, [
                *threads, '-m', args.gemma.expanduser().resolve(strict=True), '-c', '4096', '-ngl', '99', '-np', '1',
                '--jinja', '--no-webui', '--reasoning', 'off'], out / 'gemma.log', 'listening on {url}'))
            engine = Engine(http, asr, tts, gemma, args)
        warm = np.concatenate([p async for p in engine.tts('What is the capital of France?')])
        heard = await engine.asr(decimate(warm[:len(warm) // 3 * 3]))
        said = ''.join([t async for t in engine.reply([], heard)])
        log('warmup', repr(heard), repr(said), 'load', os.getloadavg())
        utts = sorted(args.utts.glob('u*.aiff'))
        PCM.update({u: pcm_of(u) for u in utts})
        log('args', json.dumps({k: str(v) for k, v in vars(args).items()}), 'utterances', len(utts))
        k, premature = 0, 0
        for n in range(args.calls):
            batch = [utts[(k + j) % len(utts)] for j in range(args.turns)]
            k += args.turns
            premature += await one_call(engine, n, batch, out, args, log)
            await asyncio.sleep(1)
        log('done premature_endpoints', premature, 'load', os.getloadavg())


def parse(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('out', type=Path)
    ap.add_argument('calls', type=int)
    ap.add_argument('turns', type=int)
    ap.add_argument('utts', type=Path)
    ap.add_argument('--label', default='B')
    ap.add_argument('--rev', default='local')
    ap.add_argument('--endpoint', choices=('energy', 'smart'), default='smart')
    ap.add_argument('--probe-ms', type=int, default=200)
    ap.add_argument('--step-ms', type=int, default=200)
    ap.add_argument('--max-ms', type=int, default=1000)
    ap.add_argument('--threshold', type=float, default=0.5)
    ap.add_argument('--stream-tts', action='store_true', help='speak each clause as soon as Gemma finishes it')
    ap.add_argument('--min-words', type=int, default=3)
    ap.add_argument('--trim-lead', action='store_true', help='drop TTS leading silence')
    ap.add_argument('--threads', type=int, default=0,
                    help='CPU threads per model server (0 = server default); spinning servers can starve the loops')
    ap.add_argument('--liquid-dir', type=Path, default=Path('/Volumes/storage/agents/poteto/z0live-e2e/models/'
                                                            'lfm25-audio'))
    ap.add_argument('--gemma', type=Path, default=Path.home() / '.local/share/z0live/models/gemma4-e4b.gguf')
    ap.add_argument('--llama-server', type=Path, default=Path.home() /
                    '.local/opt/llama.cpp/b12527/llama-b12527/llama-server')
    ap.add_argument('--stack', help='climb_slots spec stt=..,tts=..,brain=.. (default: the shipped #253 stack)')
    ap.add_argument('--lfm3-quant', default='Q4_K_M')
    ap.add_argument('--lfm3-mmproj', default='Q8_0')
    ap.add_argument('--brain-quant', default='Q8_0')
    ap.add_argument('--llama-extra', nargs='*', default=[], help='extra llama-server flags for LFM3 servers')
    ap.add_argument('--share-l3', action='store_true', help='one LFM3-Audio server for speech in and out')
    ap.add_argument('--voice', default='male')
    ap.add_argument('--stt-python', default=str(Path.home() / '.local/share/z0live/venvs/lure-r810/bin/python'))
    ap.add_argument('--whisper-model', default='mlx-community/whisper-large-v3-turbo')
    ap.add_argument('--lure-python', default=str(Path.home() / '.local/share/z0live/venvs/lure-r810/bin/python'))
    ap.add_argument('--lure-model', type=Path, default=Path.home() / 'workspace/sandbox/tek/lure-studio/data/lure-turbo')
    ap.add_argument('--lure-voice', type=Path, default=Path.home() / 'workspace/sandbox/tek/lure-studio/data/jean-ref.wav')
    ap.add_argument('--lure-voice-text', default="Okay so, honestly, I've been driving around all day, and I just want the thing to work, you know?")
    ap.add_argument('--lure-seed', type=int, default=1234)
    ap.add_argument('--lure-first-chunk-frames', type=int, default=4)
    ap.add_argument('--no-lure-snapshot', dest='lure_snapshot', action='store_false')
    return ap.parse_args(argv)


if __name__ == '__main__':
    asyncio.run(main(parse()))
