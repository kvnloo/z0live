"""Owner-turn latency paths: early release of an owner utterance, and the mic track's delay bound. No network."""
import asyncio
import unittest
from collections import Counter

from meetings.turns import COMMANDS, Turns, mode_command, streamable

try:
    from meetings.bot import SR, OwnerMic
except ImportError:  # the bot venv (livekit, aiortc) is absent: the mic tests are skipped
    OwnerMic = None

S = 96000  # bytes per second of 48 kHz s16 mono


class Streamable(unittest.TestCase):
    def test_every_command_and_each_of_its_beginnings_is_held(self):
        for seq in COMMANDS:
            if seq[0] != 'hey' or seq[1] in ('z0', 'z', 'zero'):  # "hey" alone is held too, but is no command
                self.assertTrue(mode_command(' '.join(seq)), seq)
            for n in range(1, len(seq) + 1):
                self.assertFalse(streamable(' '.join(seq[:n])), seq[:n])
                self.assertFalse(streamable(' '.join(seq[:n])[:-2]), seq[:n])  # last word cut mid-syllable

    def test_approve_and_short_or_command_like_starts_are_held(self):
        for text in ('approve', 'Approve.', 'A proof', 'approve the plan now', 'so what', 'Hey z0, switch',
                     'please enable paired thing', 'hey zero start it mode', 'zero back to the', ''):
            self.assertFalse(streamable(text), text)

    def test_ordinary_speech_is_released(self):
        for text in ('What is the capital of', 'Hey z0, what is', 'zero is a number', 'start the build for me',
                     'Can you summarize the last'):
            self.assertTrue(streamable(text), text)


class Harness:
    """Turns with scripted ASR: the prefix pass returns `prefix`, the final pass `final`."""

    def __init__(self, prefix, final, journal=None, stream=True):
        self.prefix, self.final, self.calls, self.sent, self.held, self.notes = prefix, final, [], bytearray(), [], []
        self.counts = Counter()
        self.gate = asyncio.Event()
        self.gate.set()
        self.turns = Turns(self.recognize, self.note, self.voice, lambda text: None, self.counts, journal=journal,
                           meeting_id='m', owner_ident='kevin', owner_stream=self.stream if stream else None)
        self.turns.owner_tracks.add('T1')

    async def recognize(self, pcm):
        await self.gate.wait()
        self.calls.append(len(pcm))
        return self.prefix if len(self.calls) == 1 and self.prefix is not None else self.final

    async def note(self, ident, text, start, end):
        self.notes.append(text)

    async def voice(self, ident, sid, pcm):
        self.held.append(len(pcm))

    def stream(self, ident, sid, pcm):
        self.sent += pcm
        return True

    async def say(self, seconds=3.0, hold=1.0, pace=0.0):
        """Feed an owner utterance in 20 ms frames the way Bot.pump_frames does."""
        clip, early = bytearray(), None
        for i in range(int(seconds * 50)):
            clip.extend(bytes([i % 251]) * 1920)
            if early is None and len(clip) >= hold * S:
                early = self.turns.early('kevin', 'T1', clip)
            await asyncio.sleep(pace)
        self.turns.submit('kevin', True, 'T1', bytes(clip), 0, 1, -1, 1.0, early)
        if early:
            early.end.set()
        await asyncio.gather(*self.turns.pending)
        return bytes(clip), early


class EarlyRelease(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_utterance_streams_once_in_order_and_is_still_noted(self):
        h = Harness('What is the capital of', 'What is the capital of France?')
        clip, early = await h.say()
        self.assertTrue(early.live)
        self.assertEqual(bytes(h.sent), clip)       # every byte, once, in order
        self.assertEqual(h.held, [])                # and not replayed at the end
        self.assertEqual(h.notes, ['What is the capital of France?'])
        self.assertEqual(h.counts['owner_early'], 1)
        self.assertEqual(h.calls[0], S)             # the decision used exactly the first second

    async def test_release_starts_before_the_utterance_ends(self):
        h = Harness('What is the capital of', 'full')
        clip, early, seen = bytearray(), None, None
        for i in range(150):
            clip.extend(bytes(1920))
            if early is None and len(clip) >= S:
                early = h.turns.early('kevin', 'T1', clip)
            await asyncio.sleep(0.001)
            if seen is None and h.sent:
                seen = len(clip)
        self.assertIsNotNone(seen)
        self.assertLess(seen, 2 * S)                # released within a second of the decision point
        early.end.set()
        await early.task
        self.assertEqual(len(h.sent), len(clip))

    async def test_mode_command_is_never_streamed(self):
        h = Harness('Switch to paired', 'Switch to paired brainstorming mode.')
        _, early = await h.say()
        self.assertFalse(early.live)
        self.assertEqual((bytes(h.sent), h.held), (b'', []))

    async def test_approve_is_never_streamed(self):
        h = Harness('Approve.', 'Approve.')
        _, early = await h.say(seconds=1.2)
        self.assertFalse(early.live)
        self.assertEqual(bytes(h.sent), b'')
        self.assertEqual(h.held, [int(1.2 * S)])    # no journal here, so it is ordinary held speech

    async def test_held_utterance_is_forwarded_whole_at_the_end(self):
        h = Harness('Switch to the', 'Switch to the other plan, please.')
        clip, early = await h.say()
        self.assertFalse(early.live)
        self.assertEqual((bytes(h.sent), h.held), (b'', [len(clip)]))
        self.assertEqual(h.calls, [S, len(clip)])   # 'hold' is final: no second look

    async def test_too_few_words_looks_again_half_a_second_later(self):
        h = Harness('So, what', 'So, what do you think about that?')
        clip, early = await h.say(pace=0.002)
        self.assertTrue(early.live)
        self.assertEqual(h.calls[:2], [S, S + S // 2])
        self.assertEqual((bytes(h.sent), h.held), (clip, []))

    async def test_looks_are_bounded(self):
        h = Harness('Um', 'Um')
        clip, early = await h.say(seconds=6.0, pace=0.002)
        self.assertFalse(early.live)
        self.assertEqual(h.calls, [S, S + S // 2, 2 * S, len(clip)])
        self.assertEqual(h.held, [len(clip)])

    async def test_short_utterance_never_asks_for_an_early_decision(self):
        h = Harness(None, 'Yes.')
        clip, early = await h.say(seconds=0.8)
        self.assertIsNone(early)
        self.assertEqual((h.calls, h.held), ([len(clip)], [len(clip)]))

    async def test_without_a_stream_transport_nothing_changes(self):
        h = Harness(None, 'What is the capital of France?', stream=False)
        clip, early = await h.say()
        self.assertIsNone(early)
        self.assertEqual((h.calls, h.held), ([len(clip)], [len(clip)]))

    async def test_streamed_audio_that_turns_out_to_be_approve_does_not_approve(self):
        class Journal:
            def latest(self, mid):
                raise AssertionError('a streamed utterance must not reach the journal')
        h = Harness('a proof of it', 'approve', journal=Journal())
        _, early = await h.say()
        self.assertTrue(early.live)
        self.assertEqual(h.counts['approval_voice_rejected:streamed'], 1)
        self.assertEqual(h.held, [])

    async def test_owner_leaving_stops_the_stream(self):
        h = Harness('What is the capital of', 'full')
        clip = bytearray(bytes(S))
        early = h.turns.early('kevin', 'T1', clip)
        for _ in range(5):
            await asyncio.sleep(0.01)
        self.assertEqual(len(h.sent), S)
        h.turns.owner_left('T1')
        clip.extend(bytes(S))
        await asyncio.wait_for(early.task, 1)
        self.assertEqual(len(h.sent), S)            # nothing after the track was revoked

    async def test_revoked_before_the_decision_releases_nothing(self):
        h = Harness('What is the capital of', 'full')
        h.gate.clear()
        clip = bytearray(bytes(S))
        early = h.turns.early('kevin', 'T1', clip)
        await asyncio.sleep(0)
        h.turns.owner_left('T1')
        h.gate.set()
        await early.task
        self.assertFalse(early.live)
        self.assertEqual(bytes(h.sent), b'')

    async def test_utterance_that_ends_while_asr_is_busy_takes_the_held_path(self):
        h = Harness(None, 'What is the capital of France?')
        async with h.turns.asr:                     # a guest clip is being transcribed
            clip = bytearray(bytes(S))
            early = h.turns.early('kevin', 'T1', clip)
            h.turns.submit('kevin', True, 'T1', bytes(clip), 0, 1, -1, 1.0, early)
            early.end.set()
            await asyncio.sleep(0)
        await asyncio.gather(*h.turns.pending)
        self.assertFalse(early.live)
        self.assertEqual((h.calls, h.held, bytes(h.sent)), ([S], [S], b''))

    async def test_asr_failure_on_the_prefix_falls_back_to_the_held_path(self):
        h = Harness('x', 'What is the capital of France?')
        real, n = h.recognize, []

        async def flaky(pcm):
            n.append(1)
            if len(n) == 1:
                raise RuntimeError('asr down')
            return await real(pcm)
        h.turns.recognize = flaky
        h.prefix = None
        clip, early = await h.say()
        self.assertFalse(early.live)
        self.assertEqual(h.held, [len(clip)])


@unittest.skipIf(OwnerMic is None, 'bot venv not installed')
class Mic(unittest.TestCase):
    def test_live_audio_never_sits_more_than_200ms_behind(self):
        mic = OwnerMic()
        for _ in range(150):                        # 1.5 s arrives before the peer reads anything
            mic.push_live(bytes(960))
            self.assertLessEqual(len(mic.buf), SR * 2 * 200 // 1000)
        self.assertGreater(mic.skipped, 0)
        self.assertEqual(len(mic.buf) % 2, 0)

    def test_live_audio_within_the_bound_is_untouched(self):
        mic = OwnerMic()
        for i in range(15):
            mic.push_live(bytes([i]) * 960)
        self.assertEqual((len(mic.buf), mic.skipped), (15 * 960, 0))

    def test_a_queued_utterance_is_kept_whole(self):
        mic = OwnerMic()
        mic.push(bytes(12 * SR * 2))
        self.assertEqual(len(mic.buf), 12 * SR * 2)


if __name__ == '__main__':
    unittest.main()
