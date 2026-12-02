"""Local voice cascade: endpointer (energy + smart-turn v3) -> Liquid ASR -> Gemma -> Liquid TTS.

Shared by the live engine (local_voice_server.py) and the replay bench (bench/local_e2e.py,
bench/local_voice_replay.py). Model servers are llama.cpp-style OpenAI chat endpoints on loopback.
"""
import asyncio
import base64
import io
import json
import os
import re
import socket
import time
import wave
from collections import deque
from contextlib import aclosing, asynccontextmanager, suppress
from pathlib import Path

import numpy as np

RATE, ASR_RATE = 48000, 16000  # phone rate; ASR / smart-turn rate
LEVEL_ON = 800  # mobile_live.LEVEL_ON: s16 peak that counts as sound
SMART_TURN = Path(os.environ.get('SMART_TURN_ONNX', Path.home() / '.local/share/z0live/models/smart-turn-v3.2-cpu.onnx'))
LIQUID = 'LFM2.5-Audio-1.5B-Q4_0.gguf'
RUNNER = 'llama-liquid-audio-macos-arm64'
SYSTEM = ('You are on a voice call. Respond naturally in one short, complete spoken sentence. '
          'Answer general knowledge and reasoning questions directly. Use supplied context for personal facts. '
          'For unavailable personal or live information, or requests to take an external action, '
          'say only SKIP. You have no tools.')
DEFER = "I can't check that from here."



def message(role, content):
    return {'role': role, 'content': content}


@asynccontextmanager
async def server(binary, args, log, ready):
    binary = binary.expanduser().resolve(strict=True)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    env = {k: v for k, v in os.environ.items() if not k.startswith(('LLAMA_', 'GGML_'))}
    with log.open('wb') as stream:
        proc = await asyncio.create_subprocess_exec(
            binary, '--host', '127.0.0.1', '--port', str(port), '--offline', *args,
            stdout=stream, stderr=stream, cwd=binary.parent, env=env)
    try:
        deadline = time.monotonic() + float(os.environ.get('LOCAL_SERVER_READY_S', 90))
        with log.open('rb') as reader:
            while proc.returncode is None and time.monotonic() < deadline:
                if any(ready.format(url=url).encode() in line for line in reader):
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError(f'Model server did not start; see {log}')
        yield url
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()


async def deltas(http, url, messages, **options):
    async with http.post(url + '/v1/chat/completions', allow_redirects=False,
                         json=dict(messages=messages, stream=True, **options)) as response:
        if response.status != 200 or response.content_type != 'text/event-stream':
            raise RuntimeError(f'Unexpected model HTTP response: {response.status}')
        stop = False
        async for line in response.content:
            if not line.startswith(b'data:'):
                continue
            data = line[5:].strip()
            if data == b'[DONE]':
                if stop:
                    return
                break
            event = json.loads(data)
            if 'error' in event:
                raise RuntimeError('Model reported a stream error')
            choice = event['choices'][0]
            if choice['finish_reason'] is not None:
                if choice['finish_reason'] != 'stop':
                    raise RuntimeError(f'Incomplete generation: {choice["finish_reason"]}')
                stop = True
            yield choice['delta']
        raise RuntimeError('Model stream did not finish with stop and [DONE]')


def audio_message(pcm):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setparams((1, 2, ASR_RATE, 0, 'NONE', 'not compressed'))
        w.writeframes(pcm.astype('<i2', copy=False).tobytes())
    return [{'type': 'input_audio', 'input_audio': {
        'format': 'wav', 'data': base64.b64encode(buf.getvalue()).decode()}}]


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


CLAUSE = re.compile(r'[.!?;:,—](?=\s)|[.!?]$')


class Cascade:
    """ASR -> reply -> TTS against three OpenAI-shaped local servers (Liquid ASR, Gemma, Liquid TTS)."""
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

    def reply(self, history, user, system=SYSTEM):
        return self.text(self.gemma_url, [message('system', system), *history[-6:], message('user', user)],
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
