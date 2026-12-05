"""ttfw carry-over diagnostic on synthetic traces: ttfw_s keeps its contract, the diagnostic counts only late turn.done."""
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import call_rubric  # noqa: E402

W = 1_800_000_000.0


def user_done(wall):
    return {"ev": "rx", "type": "turn.done", "wall": wall, "t": wall - W,
            "event": {"turn": {"role": "user", "transcript": "synthetic words for the fixture"}}}


def audio(wall, direction):
    return {"ev": "audio.on", "dir": direction, "wall": wall, "t": wall - W}


def score(events):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "2026-01-01" / "call.jsonl"
        path.parent.mkdir()
        rows = [{"ev": "call.created", "profile": "fixture", "rev": "r", "t": 0, "wall": W},
                {"ev": "call.start", "t": 0.01, "wall": W + 0.01}] + events
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return call_rubric.score_call(str(path))


# 1. Normal turn: the reply follows turn.done. Measured, not carry-over.
c = score([user_done(W + 10), audio(W + 10.4, "output"), user_done(W + 20)])
assert len(c["ttfw_s"]) == 1 and abs(c["ttfw_s"][0] - 0.4) < 1e-6, c
assert c["ttfw_carryover"] == 0 and len(c["ttfw_own_s"]) == 1

# 2. Late turn.done: the caller spoke at +8, the reply was audible at +9.5 (before turn.done), the caller spoke
#    again at +15 and the next output (+18) answers that later utterance. ttfw_s keeps the 8 s sample (contract);
#    the diagnostic flags and excludes it.
c = score([audio(W + 8, "input"), audio(W + 9.5, "output"), user_done(W + 10), audio(W + 15, "input"), audio(W + 18, "output"),
           user_done(W + 19)])
assert abs(c["ttfw_s"][0] - 8.0) < 1e-6, c
assert c["ttfw_carryover"] == 1 and c["ttfw_own_s"] == [], c

# 3. Reply audible before turn.done but no new caller speech: still this turn's audio, not flagged.
c = score([audio(W + 9.5, "output"), user_done(W + 10), audio(W + 13, "output"), user_done(W + 30)])
assert c["ttfw_carryover"] == 0 and len(c["ttfw_own_s"]) == 1, c

# 3b. The audio before turn.done is the PREVIOUS reply (it began before this turn's caller onset at +7), then a slow
#     reply with a "hello?" at +14 while waiting: a genuinely slow turn, never flagged.
c = score([audio(W + 5, "output"), audio(W + 7, "input"), user_done(W + 10), audio(W + 14, "input"),
           audio(W + 18, "output"), user_done(W + 30)])
assert c["ttfw_carryover"] == 0 and len(c["ttfw_own_s"]) == 1 and abs(c["ttfw_own_s"][0] - 8.0) < 1e-6, c

# 3c. No caller onset recorded since the previous turn: cannot tell whose audio it is, never flagged.
c = score([audio(W + 9.5, "output"), user_done(W + 10), audio(W + 15, "input"), audio(W + 18, "output"),
           user_done(W + 19)])
assert c["ttfw_carryover"] == 0 and len(c["ttfw_own_s"]) == 1, c

# 4. Aggregate: diagnostics are reported, verdict targets are unchanged.
agg = call_rubric.aggregate([score([audio(W + 8, "input"), audio(W + 9.5, "output"), user_done(W + 10), audio(W + 15, "input"),
                                    audio(W + 18, "output"), user_done(W + 19), audio(W + 19.3, "output")])])
assert agg["ttfw_carryover_turns"] == 1 and agg["ttfw_p90_excl_carryover_s"] is not None, agg
assert all(m not in ("ttfw_carryover_turns", "ttfw_p90_excl_carryover_s") for m, _, _ in call_rubric.TARGETS)
print("ok")
