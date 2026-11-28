"""Replay finalized turns into the phone adapter; replace only provider signaling/media."""
import asyncio
import json
import os
import tempfile
import time
import unittest
import wave
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import av
import mobile_live as live


class Wire:
    readyState = 'open'

    def __init__(self):
        self.events = []

    def send(self, raw):
        self.events.append(json.loads(raw))


class Leg:
    def __init__(self):
        self.channel = Wire()
        self.ready = asyncio.Event()
        self.media_ready = asyncio.Event()
        self.peer = SimpleNamespace(connectionState='connected')
        self.output = self
        self.readyState = 'live'
        self.active = False
        self.closed = False
        self.sample = 800

    def attach(self, mic):
        self.mic = mic

    def activate(self):
        self.active = True

    async def close(self):
        self.active = False
        self.closed = True

    async def recv(self):
        await asyncio.sleep(.02)
        frame = av.AudioFrame(format='s16', layout='mono', samples=960)
        frame.sample_rate, frame.pts, frame.time_base = 48000, 0, Fraction(1, 48000)
        frame.planes[0].update(self.sample.to_bytes(2, 'little', signed=True) * 960)
        return frame


class VoiceSwapReplay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'voices.json'
        env = patch.dict(os.environ, {'Z0LIVE_VOICES_FILE': str(self.path), 'Z0LIVE_MIDCALL_VOICE_SWAP': '1'})
        self.addCleanup(env.stop)
        env.start()
        with (patch.object(live, 'voice_engine', return_value='gpt-live'),
              patch.object(live.guest_voice, 'configured', return_value=None),
              patch.object(live.passthru, 'enabled', return_value=False)):
            self.call = live.Call(live.Manager(None), profile='tek')
        await self.call.subscription.close()
        self.call.subscription = Leg()
        self.call.subscription.active = True
        self.call.subscription.ready.set()
        self.call.primary_audio = live.Speaker(self.call.subscription.output)
        self.call.microphone = (None, SimpleNamespace(level=SimpleNamespace(on=None)))
        self.call.subscribe_mic = object
        self.call.opening_context = self.call.brief_events('Fixture persona')
        self.call.relay = None
        self.call.mobile_dc = Wire()
        self.candidates = []
        self.call.new_subscription = self.new_leg
        self.call.heard_user = True
        self.addAsyncCleanup(self.call.close, 'test')

    def new_leg(self):
        leg = Leg()
        leg.sample += 100 * (len(self.candidates) + 1)
        self.candidates.append(leg)
        return leg

    async def signal(self, _http, peer, _persona, voice, _trace, *, leg):
        self.assertEqual(leg, 'primary')
        await asyncio.sleep(.04)
        for leg in self.candidates:
            if leg.peer is peer:
                leg.voice = voice
                leg.ready.set()
                leg.media_ready.set()
                return
        raise AssertionError('Unexpected peer')

    def turn(self, role, text):
        for kind in ['turn.created', 'turn.done']:
            self.call.message(json.dumps({'type': kind, 'turn': {'role': role, 'transcript': text}}), True)

    async def test_three_voice_swaps_keep_one_call_and_one_confirmation_each(self):
        call = self.call
        mobile, ledger = call.mobile, call.item_of
        ledger['d1'] = 'fixture-ledger-item'
        call.hermes_path['d1'] = 'background'
        call.ask_dids['test'] = 'd1'
        lane_state = call.ask_dids
        self.turn('user', 'Remember the code word plum.')
        self.turn('assistant', 'Plum.')
        gaps, pcm, pts = [], [], []
        with patch.object(live, 'start_subscription', self.signal):
            for voice in ['ember', 'cove', 'ember']:
                old = call.subscription
                first = await call.primary_audio.recv()
                pcm.append(bytes(first.planes[0])); pts.append(first.pts)
                began = time.monotonic()
                self.turn('user', 'Switch to ' + voice + '.')
                for _ in range(120):
                    if old.closed:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(old.closed, f'provider not retired: {voice}, candidates={len(self.candidates)}, '
                                f'task={call.voice_swap_task}, approval horizon={call.approval_quiet_until}')
                await call.voice_swap_task
                frame = await call.primary_audio.recv()
                pcm.append(bytes(frame.planes[0])); pts.append(frame.pts)
                gaps.append(round(1000 * (time.monotonic() - began)))
                self.assertEqual(call.subscription.voice, voice)
                self.assertIs(call.mobile, mobile)
                self.assertIs(call.item_of, ledger)
                self.assertIs(call.ask_dids, lane_state)
                events = call.subscription.channel.events
                texts = [c['text'] for e in events for c in e.get('content', [])]
                self.assertTrue(any('Fixture persona' in t for t in texts))
                self.assertIn('fixture-ledger-item', ''.join(texts))
                self.assertIn('Plum.', ''.join(texts))
                self.assertEqual(sum('This is the new voice.' in t for e in events if e.get('channel') == 'speakable'
                                     for t in [c['text'] for c in e.get('content', [])]), 1)
                self.assertEqual(live.voice_prefs.voice('gpt-live', self.path), voice)
                self.turn('assistant', 'This is the new voice.')
        self.assertEqual(pts, list(range(0, 960 * len(pts), 960)))
        spoken = [e['delta'] for e in call.mobile_dc.events if e['type'] == 'session.input_transcript.delta']
        self.assertEqual(spoken, ['Remember the code word plum.', 'Switch to ember.', 'Switch to cove.', 'Switch to ember.'])
        self.assertTrue(all(gap < 1000 for gap in gaps), gaps)
        if artifact := os.environ.get('Z0LIVE_SWAP_REPLAY_WAV'):
            with wave.open(artifact, 'wb') as out:
                out.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                out.writeframes(b''.join(pcm))
        print(f'Offline finalized-command to next selected PCM frame (ms): {gaps}')

    async def test_signaling_failure_keeps_active_leg_and_does_not_save(self):
        old = self.call.subscription
        attempted = asyncio.Event()
        async def failed(*_, leg):
            attempted.set()
            raise RuntimeError('fixture rejection')
        with patch.object(live, 'start_subscription', failed):
            self.turn('user', 'Switch to Ember.')
            await self.call.voice_swap_task
        self.assertTrue(attempted.is_set())
        self.assertIs(self.call.subscription, old)
        self.assertTrue(old.active)
        self.assertTrue(self.candidates[0].closed)
        self.assertFalse(self.path.exists())

    async def test_ready_without_audio_keeps_old_leg_and_takes_next_turn(self):
        call = self.call
        old = call.subscription
        ready = asyncio.Event()
        async def signaling_without_audio(*_, leg):
            self.candidates[0].ready.set()
            ready.set()
        with patch.object(live, 'start_subscription', signaling_without_audio):
            self.turn('user', 'Switch to Ember.')
            await asyncio.wait_for(ready.wait(), 1)
            await asyncio.sleep(.08)
            self.assertIs(call.subscription, old)
            self.assertFalse(old.closed)
            self.turn('user', 'What is the code word?')
            self.turn('assistant', 'Plum.')
            self.candidates[0].media_ready.set()
            await call.voice_swap_task
        self.assertIn(('assistant', 'Plum.'), call.protocol.exchanges)
        self.assertIn(('user', 'What is the code word?'), call.protocol.exchanges)

    async def test_mute_during_signaling_cancels_the_swap(self):
        call, ready = self.call, asyncio.Event()
        old = call.subscription

        async def signal(*args, **kw):
            await self.signal(*args, **kw)
            call.muted = True
            ready.set()

        with patch.object(live, 'start_subscription', signal):
            self.turn('user', 'Switch to Ember.')
            await asyncio.wait_for(ready.wait(), 1)
            task = call.voice_swap_task
            assert task is not None
            await asyncio.wait_for(task, 2)
        self.assertIs(call.subscription, old)
        self.assertTrue(old.active)
        self.assertTrue(self.candidates[0].closed)
        self.assertFalse(self.path.exists())
