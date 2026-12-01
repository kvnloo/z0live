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
from local_voice_replay import DEFER, LIQUID, RUNNER, SYSTEM, audio_message, deltas, message, server  # noqa: E402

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


class SmartTurn:
    """pipecat-ai smart-turn v3 (ONNX, CPU): P(turn complete) from the last 8 s of 16 kHz audio."""
    def __init__(self, path):
        import onnxruntime as ort
        from transformers import WhisperFeatureExtractor
        so = ort.SessionOptions()
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.inter_op_num_threads, so.intra_op_num_threads = 1, 2
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(str(path), sess_options=so)
        self.features = WhisperFeatureExtractor(chunk_length=8)

    def __call__(self, audio):
        n = 8 * ASR_RATE
        audio = audio[-n:] if len(audio) > n else np.pad(audio, (n - len(audio), 0))
        x = self.features(audio, sampling_rate=ASR_RATE, return_tensors='np', padding='max_length',
                          max_length=n, truncation=True, do_normalize=True).input_features.astype(np.float32)
        return float(self.session.run(None, {'input_features': x})[0].reshape(-1)[0])


class Endpointer:
    """20 ms frames -> a committed utterance. Speech = peak >= LEVEL_ON, so silence starts where the trace's
    speech_end does. `energy`: commit after max_ms of silence. `smart`: ask smart-turn at probe_ms of silence and
    every step_ms after; commit on P >= threshold, or at max_ms regardless."""
    def __init__(self, mode, probe_ms, step_ms, max_ms, threshold, smart=None, trace=None):
        self.mode, self.smart, self.trace, self.threshold = mode, smart, trace, threshold
        self.probe, self.step, self.max = probe_ms // 20, max(1, step_ms // 20), max_ms // 20
        self.pre, self.active, self.run, self.quiet, self.next_probe = deque(maxlen=8), [], 0, 0, 0
        self.onset = False

    def feed(self, frame16):
        """-> committed 16 kHz utterance or None; sets self.onset on the frame that starts speech."""
        self.onset = False
        loud = max(int(frame16.max()), -int(frame16.min())) >= LEVEL_ON
        if not self.active:
            self.pre.append(frame16)
            self.run = self.run + 1 if loud else 0
            if self.run >= 3:
                self.active, self.quiet, self.next_probe, self.onset = list(self.pre), 0, self.probe, True
            return None
        self.active.append(frame16)
        if loud:
            self.quiet, self.next_probe = 0, self.probe
            return None
        self.quiet += 1
        done = self.quiet >= self.max or len(self.active) >= 1500
        if not done and self.mode == 'smart' and self.quiet >= self.next_probe:
            t = time.monotonic()
            p = self.smart(np.concatenate(self.active).astype(np.float32) / 32768)
            self.trace('endpoint.probe', silence_ms=self.quiet * 20, p=round(p, 3),
                       ms=round((time.monotonic() - t) * 1000, 1))
            done, self.next_probe = p >= self.threshold, self.quiet + self.step
        if not done:
            return None
        pcm = np.concatenate(self.active[:len(self.active) - max(0, self.quiet - 8)])
        self.active, self.run, self.quiet = [], 0, 0
        self.pre.clear()
        return pcm


def decimate(frame48):
    """48 kHz -> 16 kHz by averaging sample triples (a crude low-pass is enough for ASR and smart-turn)."""
    return frame48.reshape(-1, 3).astype(np.int32).mean(axis=1).astype(np.int16)


def pcm_of(path):
    rs = av.AudioResampler(format='s16', layout='mono', rate=RATE)
    parts = []
    with av.open(str(path)) as c:
        for f in c.decode(audio=0):
            parts += [np.frombuffer(bytes(o.planes[0]), np.int16)[:o.samples] for o in rs.resample(f)]
    return np.concatenate(parts)


CLAUSE = re.compile(r'[.!?;:,—](?=\s)|[.!?]$')


class Engine:
    def __init__(self, http, asr, tts, gemma, args):
        self.http, self.asr_url, self.tts_url, self.gemma_url, self.args = http, asr, tts, gemma, args

    async def text(self, url, messages, **options):
        async with aclosing(deltas(self.http, url, messages, **options)) as stream:
            async for d in stream:
                if d.get('content'):
                    yield d['content']

    async def asr(self, pcm16):
        parts = [t async for t in self.text(self.asr_url, [message('system', 'Perform ASR.'),
                 message('user', audio_message(pcm16))], reset_context=True, max_tokens=512)]
        return ''.join(parts).strip()

    def reply(self, history, user):
        return self.text(self.gemma_url, [message('system', SYSTEM), *history[-6:], message('user', user)],
                         temperature=0, max_tokens=96, chat_template_kwargs={'enable_thinking': False})

    async def tts(self, text):
        import base64
        msgs = [message('system', 'Perform TTS. Use the US male voice.'), message('user', text)]
        lead = self.args.trim_lead
        async with aclosing(deltas(self.http, self.tts_url, msgs, reset_context=True, max_tokens=256)) as stream:
            async for d in stream:
                if chunk := d.get('audio_chunk'):
                    pcm = np.frombuffer(base64.b64decode(chunk['data']), '<f4')
                    out = np.repeat((np.clip(pcm, -1, 1) * 32767).astype(np.int16), 2)  # 24 -> 48 kHz
                    if lead:  # drop leading near-silence (below -50 dBFS) before the first voiced sample
                        voiced = np.flatnonzero(np.abs(out.astype(np.int32)) >= 104)
                        if not len(voiced):
                            continue
                        out, lead = out[max(0, voiced[0] - 480):], False  # keep 10 ms of onset
                    yield out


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
    trace('call.created', engine='local', model=f'liquid-asr+gemma4-e4b+liquid-tts/{args.endpoint}',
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
    models = args.liquid_dir.expanduser().resolve()
    liquid = models / RUNNER / RUNNER / 'llama-liquid-audio-server'
    threads = ['-t', str(args.threads)] if args.threads else []
    largs = [*threads, '-c', '2048', '-ngl', 'all', '-s', '42', '-m', models / LIQUID, '-mm', models / ('mmproj-' + LIQUID),
             '-mv', models / ('vocoder-' + LIQUID), '--tts-speaker-file', models / ('tokenizer-' + LIQUID)]
    async with ClientSession(timeout=ClientTimeout(total=60), trust_env=False) as http, AsyncExitStack() as stack:
        asr = await stack.enter_async_context(server(liquid, largs, out / 'asr.log', 'Server ready at {url}'))
        tts = await stack.enter_async_context(server(liquid, largs, out / 'tts.log', 'Server ready at {url}'))
        gemma = await stack.enter_async_context(server(args.llama_server, [
            *threads, '-m', args.gemma.expanduser().resolve(strict=True), '-c', '4096', '-ngl', '99', '-np', '1', '--jinja',
            '--no-webui', '--reasoning', 'off'], out / 'gemma.log', 'listening on {url}'))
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
    return ap.parse_args(argv)


if __name__ == '__main__':
    asyncio.run(main(parse()))
