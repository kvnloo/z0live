"""Swappable speech-in / speech-out / brain slots for the Liquid hill climb (t_a03d3f07), behind local_cascade.Cascade.

A stack spec is `stt=<s>,tts=<t>,brain=<b>`:
  stt    liquid25 | liquid3 | whisper
  tts    liquid25 | liquid3 | lure
  brain  gemma | lfm3
`async with build(spec, http, args, out) as engine` starts only the servers the spec needs and yields an object with
the Cascade methods local_e2e.py calls (transcribe, reply, tts). Liquid 3 runs under `llama-server`: speech in is a chat
call with input_audio, speech out is POST /v1/audio/speech streamed as 24 kHz PCM16.
"""
import asyncio
import base64
import json
import struct
import sys
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import local_cascade as lc  # noqa: E402

SLOTS = {'stt': ('liquid25', 'liquid3', 'whisper'), 'tts': ('liquid25', 'liquid3', 'lure'),
         'brain': ('gemma', 'lfm3')}
LLAMA = Path('/opt/homebrew/bin/llama-server')  # b12774: knows the lfm3 architecture; the control keeps b12527
LFM3 = Path('/Volumes/storage/agents/hf/liquid')


def parse_spec(spec):
    out = dict(item.split('=', 1) for item in spec.split(','))
    if set(out) != set(SLOTS) or any(out[k] not in SLOTS[k] for k in SLOTS):
        raise ValueError(f'stack must name stt, tts, brain from {SLOTS}: {spec!r}')
    return out


def to48(pcm16_24k):
    return np.repeat(pcm16_24k, 2)


def trim(pcm48, state):
    """Drop leading near-silence (below -50 dBFS) before the first voiced sample; keep 10 ms of onset."""
    if not state['lead']:
        return pcm48
    voiced = np.flatnonzero(np.abs(pcm48.astype(np.int32)) >= 104)
    if not len(voiced):
        return None
    state['lead'] = False
    return pcm48[max(0, voiced[0] - 480):]


class Helper:
    """A python subprocess speaking length-prefixed PCM in, JSON lines out (stt_helper.py)."""
    def __init__(self, argv, log):
        self.argv, self.log, self.lock = argv, log, asyncio.Lock()

    async def __aenter__(self):
        self.proc = await asyncio.create_subprocess_exec(
            *[str(a) for a in self.argv], stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=self.log.open('wb'))
        ready = json.loads(await asyncio.wait_for(self.proc.stdout.readline(), 180))
        if not ready.get('ready'):
            raise RuntimeError('STT helper not ready')
        return self

    async def __aexit__(self, *exc):
        with suppress(ProcessLookupError):
            self.proc.kill()
        await self.proc.wait()

    async def text(self, pcm16):
        async with self.lock:
            self.proc.stdin.write(struct.pack('<I', len(pcm16)) + pcm16.astype('<i2').tobytes())
            await self.proc.stdin.drain()
            return json.loads(await self.proc.stdout.readline())['text']


class Stack(lc.Cascade):
    """Cascade whose speech-in, speech-out and brain come from callables chosen by build()."""
    def __init__(self, http, args, stt, tts, brain_url, system_options):
        super().__init__(http, None, None, brain_url, args)
        self._stt, self._tts, self.system_options = stt, tts, system_options

    def asr(self, pcm16):  # the name local_e2e.Call calls
        return self._stt(pcm16)

    def tts(self, text):
        return self._tts(text)

    def reply(self, history, user, system=lc.SYSTEM):
        return self.text(self.gemma_url, [lc.message('system', system), *history[-6:], lc.message('user', user)],
                         temperature=0, max_tokens=96, **self.system_options)


@asynccontextmanager
async def build(spec, http, args, out):
    parts = parse_spec(spec)
    threads = ['-t', str(args.threads)] if args.threads else []
    async with AsyncExitStack() as stack:
        liquid25 = args.liquid_dir.expanduser().resolve()
        run25 = liquid25 / lc.RUNNER / lc.RUNNER / 'llama-liquid-audio-server'
        l25 = [*threads, '-c', '2048', '-ngl', 'all', '-s', '42', '-m', liquid25 / lc.LIQUID,
               '-mm', liquid25 / ('mmproj-' + lc.LIQUID), '-mv', liquid25 / ('vocoder-' + lc.LIQUID),
               '--tts-speaker-file', liquid25 / ('tokenizer-' + lc.LIQUID)]
        audio3 = LFM3 / 'LFM3-Audio-2B-GGUF'
        l3 = [*threads, '-m', audio3 / f'LFM3-Audio-2B-{args.lfm3_quant}.gguf',
              '-mm', audio3 / f'mmproj-LFM3-Audio-2B-{args.lfm3_mmproj}.gguf',
              '-c', '2048', '-ngl', '99', '--temp', '0', '--jinja', '--no-webui', *args.llama_extra]

        async def start(binary, argv, name, ready):
            return await stack.enter_async_context(lc.server(binary, argv, out / f'{name}.log', ready))

        if parts['stt'] == 'liquid25':
            url = await start(run25, l25, 'stt', 'Server ready at {url}')

            async def stt(pcm):
                return await liquid_stt(http, url, pcm, reset=True, system='Perform ASR.')
        elif parts['stt'] == 'liquid3':
            url = await start(LLAMA, l3, 'stt', 'listening on {url}')

            async def stt(pcm):
                return await liquid_stt(http, url, pcm, reset=False, system='Perform ASR in English.')
        else:
            helper = await stack.enter_async_context(Helper(
                [args.stt_python, '-I', HERE / 'stt_helper.py', '--model', args.whisper_model], out / 'stt.log'))
            stt = helper.text

        state = {'lead': True}
        if parts['tts'] == 'liquid25':
            turl = await start(run25, l25, 'tts', 'Server ready at {url}')

            async def tts(text):
                state['lead'] = args.trim_lead
                async for pcm in liquid25_tts(http, turl, text, state):
                    yield pcm
        elif parts['tts'] == 'liquid3':
            turl = url if parts['stt'] == 'liquid3' and args.share_l3 else await start(LLAMA, l3, 'tts', 'listening on {url}')

            async def tts(text):
                state['lead'] = args.trim_lead
                async for pcm in liquid3_tts(http, turl, text, state, args.voice):
                    yield pcm
        else:
            from local_voice_replay import LureTTS, lure_helper_argv
            lure = await stack.enter_async_context(LureTTS(lure_helper_argv(args), out / 'lure.log'))

            async def tts(text):
                async for pcm in lure.tts(text):
                    yield pcm

        if parts['brain'] == 'gemma':
            burl = await start(args.llama_server, [
                *threads, '-m', args.gemma.expanduser().resolve(strict=True), '-c', '4096', '-ngl', '99', '-np', '1',
                '--jinja', '--no-webui', '--reasoning', 'off'], 'gemma', 'listening on {url}')
            options = {'chat_template_kwargs': {'enable_thinking': False}}
        else:
            burl = await start(LLAMA, [*threads, '-m', LFM3 / 'LFM3-1.7B-GGUF' / f'LFM3-1.7B-{args.brain_quant}.gguf',
                                       '-c', '2048', '-ngl', '99', '--jinja', '--no-webui', '--reasoning', 'off'], 'brain',
                               'listening on {url}')
            options = {}
        yield Stack(http, args, stt, tts, burl, options)


async def liquid_stt(http, url, pcm16, reset, system):
    msgs = [lc.message('system', system), lc.message('user', lc.audio_message(pcm16))]
    opts = dict(reset_context=True) if reset else {}
    parts = []
    async with aclosing(lc.deltas(http, url, msgs, max_tokens=512, **opts)) as stream:
        async for d in stream:
            if d.get('content'):
                parts.append(d['content'])
    return ''.join(parts).strip()


async def liquid25_tts(http, url, text, state):
    msgs = [lc.message('system', 'Perform TTS. Use the US male voice.'), lc.message('user', text)]
    async with aclosing(lc.deltas(http, url, msgs, reset_context=True, max_tokens=256)) as stream:
        async for d in stream:
            if chunk := d.get('audio_chunk'):
                pcm = np.frombuffer(base64.b64decode(chunk['data']), '<f4')
                out = trim(to48((np.clip(pcm, -1, 1) * 32767).astype(np.int16)), state)
                if out is not None:
                    yield out


async def liquid3_tts(http, url, text, state, voice):
    body = dict(model='lfm3', input=text, voice=voice, response_format='pcm', stream=True)
    async with http.post(url + '/v1/audio/speech', json=body) as r:
        if r.status != 200:
            raise RuntimeError(f'LFM3 speech HTTP {r.status}')
        carry = b''
        async for chunk in r.content.iter_chunked(960):
            carry += chunk
            n = len(carry) // 2 * 2
            if not n:
                continue
            pcm, carry = np.frombuffer(carry[:n], '<i2'), carry[n:]
            out = trim(to48(pcm), state)
            if out is not None:
                yield out
