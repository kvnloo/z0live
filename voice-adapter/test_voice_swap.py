"""Replay finalized turns into the phone adapter; replace only provider signaling/media."""
import array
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


ACK_S = .03  # fixture: the provider acknowledges each context item this long after it arrives


class Wire:
    readyState = 'open'

    def __init__(self):
        self.events = []
        self.sent_at = []

    def send(self, raw):
        self.events.append(json.loads(raw))
        self.sent_at.append(time.monotonic())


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
        self.reply_open = False  # the candidate's own unprompted reply (GPT-Live does this after context lands)
        self.activated_at = None

    def attach(self, mic):
        self.mic = mic

    def settled(self):
        now = time.monotonic()
        return not self.reply_open and all(now - at >= ACK_S for at in self.channel.sent_at)

    def speaking(self):
        return getattr(self, 'loud', False)

    def activate(self):
        self.active = True
        self.activated_at = time.monotonic()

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


def peak(frame):
    return max((abs(s) for s in array.array('h', bytes(frame.planes[0]))), default=0)


def texts_of(events, channel=None):
    return [c['text'] for e in events if channel in (None, e.get('channel')) for c in e.get('content', [])]


class SwapAgainstRealProviderBehaviour(VoiceSwapReplay):
    """Behaviour seen on the real GPT-Live endpoint (isolated loopback run, 11-28): the old voice answers a
    delegated "Switch to Ember" with its own "One sec." whose turn.done lands ~2.4 s later; the candidate
    acknowledges each context item and may start an unprompted reply after context lands; a recap that already
    holds "This is the new voice." plus "stay silent" kept the third confirmation from being spoken."""

    test_three_voice_swaps_keep_one_call_and_one_confirmation_each = None
    test_signaling_failure_keeps_active_leg_and_does_not_save = None
    test_ready_without_audio_keeps_old_leg_and_takes_next_turn = None
    test_mute_during_signaling_cancels_the_swap = None

    async def until(self, predicate, timeout):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(.005)
        return True

    def assistant(self, kind, text, turn_id='a1'):
        if kind == 'output_transcript.added':
            event = {'type': kind, 'item': {'text': text}}
        else:
            event = {'type': kind, 'turn': {'id': turn_id, 'role': 'assistant', 'transcript': text}}
        self.call.message(json.dumps(event), True)

    async def slow_signal(self, *args, **kw):
        await asyncio.sleep(.1)
        await self.signal(*args, **kw)

    async def test_old_leg_swap_ack_is_hushed_and_does_not_hold_cutover(self):
        call = self.call
        old = call.subscription
        old.sample = 0
        bridge = live.AudioBridge(call.primary_audio, call, 'output')
        self.turn('user', 'Remember the code word plum.')
        self.turn('assistant', 'Plum.')
        with patch.object(live, 'start_subscription', self.signal):
            began = time.monotonic()
            self.turn('user', 'Switch to Ember.')
            self.assistant('turn.created', ' One sec')
            self.assistant('output_transcript.added', ' One sec.')
            old.sample = 9000  # the old provider speaks its automatic acknowledgement
            heard = [peak(await bridge.recv()) for _ in range(3)]
            cut = await self.until(lambda: old.closed, 1.0)
            cut_s = time.monotonic() - began
        self.assertEqual(heard, [0, 0, 0], 'the swap-only acknowledgement reached the phone')
        self.assertTrue(cut, 'an open swap-only acknowledgement held the cutover')
        self.assertLess(cut_s, .5)
        seed = ''.join(texts_of(self.candidates[0].channel.events))
        self.assertNotIn('One sec', seed)
        self.assertNotIn(('assistant', 'One sec.'), call.protocol.exchanges)
        shown = [e.get('delta') for e in call.mobile_dc.events if e['type'] == 'session.output_transcript.delta']
        self.assertNotIn(' One sec.', shown)
        self.assertEqual(sum('This is the new voice.' in t for t in texts_of(self.candidates[0].channel.events,
                                                                                'speakable')), 1)

    async def test_candidate_is_seeded_and_settled_before_cutover(self):
        call = self.call
        old = call.subscription
        released = {}

        async def signal(*args, **kw):
            await self.signal(*args, **kw)
            candidate = self.candidates[-1]
            candidate.reply_open = True  # GPT-Live's unprompted "Mm-h" after the persona lands

            async def finish():
                await asyncio.sleep(.15)
                candidate.reply_open = False
                released['at'] = time.monotonic()
            asyncio.get_running_loop().create_task(finish())

        with patch.object(live, 'start_subscription', signal):
            self.turn('user', 'Switch to Ember.')
            self.assertTrue(await self.until(lambda: old.closed, 2.0))
        cand = self.candidates[0]
        events, sent = cand.channel.events, cand.channel.sent_at
        confirm = next(i for i, e in enumerate(events) if e.get('channel') == 'speakable')
        persona = [i for i, e in enumerate(events[:confirm]) if 'Fixture persona' in ''.join(texts_of([e]))]
        self.assertTrue(persona, 'persona not seeded before the confirmation')
        self.assertLess(sent[persona[0]], cand.activated_at - ACK_S, 'persona not seeded during prewarm')
        self.assertGreaterEqual(sent[confirm] - max(sent[i] for i in persona), ACK_S,
                                'confirmation requested before the persona context was acknowledged')
        self.assertGreaterEqual(cand.activated_at, released['at'], "cut over during the candidate's own reply")

    async def test_settle_cap_never_cuts_into_the_candidates_audible_reply(self):
        call = self.call
        old = call.subscription
        stopped = {}

        async def signal(*args, **kw):
            await self.signal(*args, **kw)
            candidate = self.candidates[-1]
            candidate.reply_open = candidate.loud = True  # real run 6: "Hey" still open when the 3 s cap expired

            async def finish():
                await asyncio.sleep(.25)
                candidate.loud = False
                stopped['at'] = time.monotonic()
            asyncio.get_running_loop().create_task(finish())

        with patch.object(live, 'SWAP_SETTLE_CAP_S', .05), patch.object(live, 'start_subscription', signal):
            self.turn('user', 'Switch to Ember.')
            self.assertTrue(await self.until(lambda: old.closed, 2.0))
        self.assertGreaterEqual(self.candidates[0].activated_at, stopped['at'])

    async def offair_swap(self, done_text):
        call = self.call
        old = call.subscription

        async def signal(*args, **kw):
            await self.signal(*args, **kw)
            candidate = self.candidates[-1]
            candidate.offair_turns, candidate.offair_said = {'r1'}, ' Mm-h'  # its reflex, before the cutover

        with patch.object(live, 'start_subscription', signal):
            self.turn('user', 'Switch to Ember.')
            self.assertTrue(await self.until(lambda: old.closed, 2.0))
        self.assistant('turn.done', done_text, 'r1')  # the off-air turn finishes after the cutover
        return [e.get('delta') for e in call.mobile_dc.events if e['type'] == 'session.output_transcript.delta']

    async def test_offair_reply_finishing_after_cutover_stays_off_the_phone(self):
        shown = await self.offair_swap(' Mm-h')
        self.assertNotIn(' Mm-h', shown)
        self.assertNotIn(('assistant', 'Mm-h'), self.call.protocol.exchanges)
        self.assertFalse(self.call.protocol.assistant_open)

    async def test_offair_reply_carried_into_the_confirmation_still_reaches_the_phone(self):
        shown = await self.offair_swap(' Mm-h This is the new voice.')
        self.assertIn(' Mm-h This is the new voice.', shown)

    async def test_swap_seed_omits_swap_turns_and_lets_the_confirmation_speak(self):
        call = self.call
        self.turn('user', 'Remember the code word plum.')
        self.turn('assistant', 'Plum.')
        with patch.object(live, 'start_subscription', self.signal):
            for voice in ['ember', 'cove', 'ember']:
                old = call.subscription
                self.turn('user', f'Switch to {voice}.')
                self.assertTrue(await self.until(lambda: old.closed, 2.0))
                await call.voice_swap_task
                self.turn('assistant', 'This is the new voice.')
        self.assertEqual(len(self.candidates), 3)
        for cand in self.candidates:
            developer = ''.join(texts_of(cand.channel.events, 'developer'))
            self.assertIn('Plum.', developer)
            self.assertNotIn('Switch to', developer)
            self.assertNotIn('This is the new voice', developer)
            self.assertNotIn('Stay silent until the owner speaks again', developer)
            self.assertEqual(texts_of(cand.channel.events, 'speakable'),
                             ['"Agent Final Message":\n\nThis is the new voice.'])

    async def test_result_landing_during_prewarm_stays_audible_and_holds_cutover(self):
        call = self.call
        old = call.subscription
        old.sample = 0
        bridge = live.AudioBridge(call.primary_audio, call, 'output')
        with patch.object(live, 'start_subscription', self.slow_signal):
            self.turn('user', 'Switch to Ember.')
            await asyncio.sleep(.03)
            call.speak_for('d9', 'Your build passed.')  # a Hermes worker result lands while the candidate warms up
            self.assistant('turn.created', ' Your build', 'b1')
            old.sample = 9000
            heard = [peak(await bridge.recv()) for _ in range(3)]
            await asyncio.sleep(.4)
            self.assertFalse(old.closed, 'cut over inside a bona fide reply')
            self.assistant('turn.done', ' Your build passed.', 'b1')
            old.sample = 0
            for _ in range(20):
                await bridge.recv()
            self.assertTrue(await self.until(lambda: old.closed, 2.0))
        self.assertTrue(all(h >= 9000 for h in heard), heard)
        said = [t for t in texts_of(old.channel.events, 'speakable') if 'Your build passed.' in t]
        self.assertEqual(len(said), 1)
        cand = self.candidates[0]
        self.assertFalse([t for t in texts_of(cand.channel.events, 'speakable') if 'Your build' in t])
        self.assertIn('Your build passed.', ''.join(texts_of(cand.channel.events, 'developer')))

    async def test_new_question_during_prewarm_is_answered_audibly_by_the_old_voice(self):
        call = self.call
        old = call.subscription
        old.sample = 0
        bridge = live.AudioBridge(call.primary_audio, call, 'output')
        with patch.object(live, 'start_subscription', self.slow_signal):
            self.turn('user', 'Switch to Ember.')
            self.assistant('turn.created', ' One sec')
            self.assistant('turn.done', ' One sec.')
            self.turn('user', 'What is the code word?')
            self.assistant('turn.created', ' Plum', 'c1')
            old.sample = 9000
            heard = [peak(await bridge.recv()) for _ in range(3)]
            self.assistant('turn.done', ' Plum.', 'c1')
            old.sample = 0
            for _ in range(20):
                await bridge.recv()
            self.assertTrue(await self.until(lambda: old.closed, 2.0))
        self.assertTrue(all(h >= 9000 for h in heard), heard)
        self.assertIn(('assistant', 'Plum.'), call.protocol.exchanges)
