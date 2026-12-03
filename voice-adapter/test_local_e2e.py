from fractions import Fraction
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import av
import numpy as np

import mobile_live

original_path = sys.path[:]
sys.path.insert(0, str(Path(__file__).resolve().parent / 'bench'))
try:
    import e2e_stages as es
    import local_e2e as le
finally:
    sys.path[:] = original_path

QUIET, LOUD = np.zeros(960, np.int16), np.full(960, 3000, np.int16)


class Recorder:
    def __init__(self):
        self.t0, self.rows = 0.0, []

    def __call__(self, ev, **fields):
        self.rows.append((ev, fields))


class LevelParityTest(unittest.TestCase):
    """speech_end and first audio come from input/output audio spans; the local arm must draw them exactly as the
    adapter does, or the A/B compares two different stopwatches."""

    def test_local_level_emits_the_same_spans_as_mobile_live(self):
        frames = [QUIET] * 3 + [LOUD] * 10 + [QUIET] * 5 + [LOUD] * 2 + [QUIET] * 20
        ours, theirs = Recorder(), Recorder()
        call = mock.Mock(trace=theirs, muted=False)
        live, local = mobile_live.Level(call, 'input'), le.Level(ours, 'input')
        for i, pcm in enumerate(frames):
            now = 100 + i * 0.02
            fr = av.AudioFrame(format='s16', layout='mono', samples=960)
            fr.planes[0].update(pcm.tobytes())
            fr.sample_rate, fr.pts, fr.time_base = 48000, i * 960, Fraction(1, 48000)
            with mock.patch.object(mobile_live.time, 'monotonic', return_value=now):
                live.frame(fr)
            local.frame(pcm, now)
        self.assertEqual(ours.rows, theirs.rows)
        self.assertEqual([ev for ev, _ in ours.rows], ['audio.on', 'audio.off'])


class EndpointerTest(unittest.TestCase):
    def feed(self, ep, frames):
        return [ep.feed(le.decimate(f)) for f in frames]

    def test_energy_commits_after_the_silence_window_only(self):
        ep = le.Endpointer('energy', 200, 200, 440, 0.5, trace=Recorder())
        out = self.feed(ep, [LOUD] * 10 + [QUIET] * 22)
        self.assertEqual([i for i, u in enumerate(out) if u is not None], [31])  # 22nd quiet frame = 440 ms

    def test_smart_commits_at_the_probe_when_the_model_says_complete(self):
        ep = le.Endpointer('smart', 200, 200, 1000, 0.5, smart=lambda a: 0.9, trace=Recorder())
        out = self.feed(ep, [LOUD] * 10 + [QUIET] * 12)
        self.assertEqual([i for i, u in enumerate(out) if u is not None], [19])  # 10th quiet frame = 200 ms

    def test_smart_waits_while_incomplete_and_falls_back_to_the_max_window(self):
        calls = []
        ep = le.Endpointer('smart', 200, 200, 1000, 0.5, smart=lambda a: calls.append(len(a)) or 0.1,
                           trace=Recorder())
        out = self.feed(ep, [LOUD] * 10 + [QUIET] * 50)
        self.assertEqual([i for i, u in enumerate(out) if u is not None], [59])  # 50th quiet frame = 1000 ms
        self.assertEqual(len(calls), 4)  # probes at 200, 400, 600, 800 ms

    def test_speech_resuming_restarts_the_probe_clock(self):
        p = iter([0.1, 0.9])
        ep = le.Endpointer('smart', 200, 200, 1000, 0.5, smart=lambda a: next(p), trace=Recorder())
        out = self.feed(ep, [LOUD] * 5 + [QUIET] * 10 + [LOUD] * 5 + [QUIET] * 10)
        self.assertEqual([i for i, u in enumerate(out) if u is not None], [29])


class CascadeStagesTest(unittest.TestCase):
    def test_cascade_transcript_after_commit_counts_as_stt(self):
        rows = [{"t": 0.0, "ev": "call.created", "rev": "local", "engine": "local"},
                {"t": 1.0, "ev": "audio.on", "dir": "input"},
                {"t": 2.6, "ev": "audio.off", "dir": "input", "at": 2.3},
                {"t": 2.5, "ev": "rx", "src": "provider", "type": "turn.done",
                 "event": {"turn": {"role": "user", "transcript": ""}}},
                {"t": 2.5, "ev": "rx", "src": "provider", "type": "turn.created",
                 "event": {"turn": {"role": "assistant"}}},
                {"t": 2.6, "ev": "rx", "src": "provider", "type": "input_transcript.added",
                 "event": {"item": {"text": "hi there"}}},
                {"t": 2.7, "ev": "rx", "src": "provider", "type": "output_transcript.added", "event": {}},
                {"t": 2.8, "ev": "tts.first_pcm"},
                {"t": 2.9, "ev": "audio.on", "dir": "output"}]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'x.jsonl'
            p.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            [t] = es.turns_of(p)
        self.assertEqual((t['vad'], t['stt'], t['routing'], t['first_token'], t['tts_first'], t['first_audio']),
                         (0.2, 0.3, 0.0, 0.4, 0.5, 0.6))
        self.assertEqual(t['text'], 'hi there')


if __name__ == '__main__':
    unittest.main()
