import json
from pathlib import Path
import sys
import tempfile
import unittest

original_path = sys.path[:]
sys.path.insert(0, str(Path(__file__).resolve().parent / 'bench'))
try:
    import e2e_stages as es
finally:
    sys.path[:] = original_path


def rx(t, typ, **event):
    return {"t": t, "ev": "rx", "src": "provider", "type": typ, "event": {"type": typ, **event}}


def user_done(t, text):
    return rx(t, "turn.done", turn={"role": "user", "transcript": text})


class E2EStagesTest(unittest.TestCase):
    def write(self, rows):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = Path(d.name) / "100000-hermes-subscription-x.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def test_stages_from_trace_timestamps(self):
        p = self.write([
            {"t": 0.0, "ev": "call.created", "rev": "abc", "engine": "gpt-live"},
            {"t": 1.0, "ev": "audio.on", "dir": "input"},
            rx(2.0, "input_transcript.added"),
            {"t": 2.8, "ev": "audio.off", "dir": "input", "at": 2.5},
            user_done(4.5, " hi"),
            rx(4.51, "turn.created", turn={"role": "assistant"}),
            rx(4.6, "output_transcript.added"),
            {"t": 4.9, "ev": "audio.on", "dir": "output"},
        ])
        [t] = es.turns_of(p)
        self.assertEqual((t["vad"], t["stt"], t["routing"], t["first_token"], t["first_audio"]),
                         (2.0, -0.5, 0.01, 2.1, 2.4))

    def test_turn_without_reply_before_next_commit_is_no_reply(self):
        p = self.write([
            {"t": 0.0, "ev": "call.created", "rev": "abc"},
            {"t": 1.0, "ev": "audio.on", "dir": "input"},
            {"t": 1.5, "ev": "audio.off", "dir": "input", "at": 1.2},
            user_done(2.0, " one"),
            {"t": 3.0, "ev": "audio.on", "dir": "input"},
            {"t": 3.5, "ev": "audio.off", "dir": "input", "at": 3.2},
            user_done(4.0, " two"),
            {"t": 4.3, "ev": "audio.on", "dir": "output"},
        ])
        first, second = es.turns_of(p)
        self.assertEqual(first.get("skip"), "no_reply")
        self.assertEqual(second["first_audio"], 1.1)
        s = es.summary([first, second])
        self.assertEqual((s["measured"], s["no_reply"], s["first_audio"]["p50_ms"]), (1, 1, 1100))
        self.assertFalse(s["meets_target"])  # needs 50 measured turns

    def test_nearest_rank_percentile(self):
        self.assertEqual(es.pct([1, 2, 3, 4], .5), 2)
        self.assertEqual(es.pct(list(range(1, 101)), .95), 95)


if __name__ == "__main__":
    unittest.main()
