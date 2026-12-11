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


def ev_at(name, wall, **extra):
    return {"ev": name, "wall": W + wall, "t": wall, **extra}



# ---- R34: background_owns cards covered by a delivered answer; review-agree SKIPs are not lane failures -----------
def tier(wall, did, text="", errors=None, name="fast"):
    return ev_at("lanes.tier", wall, did=did, tier=name, text=text, errors=errors or {})


def skipped(wall, did, reason, lanes=("l1",), **extra):
    return ev_at("lanes.card_skipped", wall, did=did, reason=reason, lanes=list(lanes), **extra)


# 8. A background_owns card is covered when its delegation's answer reached the voice (delegation.spoken) at or before the skip ...
spk = lambda wall, did="d1", **x: ev_at("delegation.spoken", wall, did=did, **x)
c = score([ev_at("delegation.start", 1, did="d1"), spk(5), skipped(9, "d1", "background_owns")])
assert c["cards_covered"] == 1 and c["cards_stale"] == 0, c
c = score([spk(9), skipped(9, "d1", "background_owns")])  # same instant counts
assert c["cards_covered"] == 1, c
# ... never on a bare delegation.done, an unanswered ask, a later answer, another did, or a failed/dropped delegation.
for evs in ([ev_at("delegation.start", 1, did="d1"), skipped(9, "d1", "background_owns")],
            [ev_at("delegation.done", 5, did="d1"), skipped(9, "d1", "background_owns")],
            [spk(5, "d2"), skipped(9, "d1", "background_owns")],
            [spk(5), ev_at("delegation.dropped_after_close", 6, did="d1"), skipped(9, "d1", "background_owns")],
            [spk(5), skipped(9, "d1", "background_owns"), ev_at("delegation.failed", 10, did="d1")]):
    c = score(evs)
    assert c["cards_covered"] == 0 and c["cards_stale"] == 1, (evs, c)
# R35: mobile_live.background_owns is true while the delegation is still active, so the skip routinely comes BEFORE
# the answer's delegation.spoken (12 of 72 live skips preceded delegation.done). Covered whenever the same did is
# spoken later in the call; still stale if it is then dropped/failed/refused, or never spoken, or another did's answer.
c = score([ev_at("delegation.start", 1, did="d1"), skipped(9, "d1", "background_owns"), spk(12)])
assert c["cards_covered"] == 1 and c["cards_stale"] == 0, c
for evs in ([skipped(9, "d1", "background_owns"), spk(12), ev_at("delegation.dropped_after_close", 13, did="d1")],
            [skipped(9, "d1", "background_owns"), ev_at("delegation.done", 12, did="d1")],
            [skipped(9, "d1", "background_owns"), spk(12, "d2")]):
    c = score(evs)
    assert c["cards_covered"] == 0 and c["cards_stale"] == 1, (evs, c)
# R35: a lane interrupted by SIGINT (reason=cancelled) left no card unspoken: reported, outside the stale share.
# reason=failed (any other exit, timeout, done-without-summary) stays stale even when the ask was spoken.
c = score([spk(5), skipped(9, "d1", "cancelled", lanes=("a", "b")), skipped(10, "d1", "failed")])
assert (c["cards_cancelled"], c["cards_stale"], c["cards_covered"]) == (2, 1, 0), c
assert call_rubric.aggregate([score([skipped(9, "d1", "cancelled")])])["cards_stale_pct"] == 0.0
assert call_rubric.aggregate([score([skipped(9, "d1", "cancelled"), skipped(10, "d1", "failed")])])["cards_stale_pct"] == 100.0
# Only background_owns is covered: other reasons stay stale even when the ask was spoken.
for reason in ("failed", "floor_busy", "unverified", "unmapped", "superseded", "already_said"):
    c = score([spk(5), skipped(9, "d1", reason)])
    assert c["cards_covered"] == 0 and c["cards_stale"] == 1, (reason, c)
# Spoken and covered cards both count as handled; stale share = stale / (stale + spoken + covered).
agg = call_rubric.aggregate([score([spk(5), skipped(9, "d1", "background_owns", lanes=("a", "b", "c")),
                                    skipped(10, "d1", "failed"), ev_at("lanes.card_spoken", 11, did="d1", lanes=["z"])])])
assert agg["cards_covered"] == 3 and agg["cards_stale_pct"] == 20.0, agg
assert call_rubric.aggregate([score([skipped(9, "d1", "failed")])])["cards_stale_pct"] == 100.0

# 9. Lane SKIP: a slower tier that SKIPs after an earlier tier of the same request answered is agreeing (REVIEW prompt),
#    not abstaining. A first-answer SKIP, or a SKIP for a request nobody answered, is still a skip.
c = score([tier(1, "d1", "Sunny."), tier(2, "d1", errors={"m": "SKIP"}, name="medium"),
           tier(3, "d2", errors={"m": "SKIP"}), tier(4, "d2", errors={"m": "SKIP"}, name="medium")])
assert (c["lane_tiers"], c["lane_skip"], c["lane_review_agree"]) == (4, 2, 1), c
assert call_rubric.aggregate([c])["lane_skip_pct"] == round(100 * 2 / 3, 1)
# A SKIP before the answer is not review-agree, and a missing did never matches another missing did.
c = score([tier(1, "d1", errors={"m": "SKIP"}), tier(2, "d1", "Late answer.", name="medium"),
           tier(3, None, "No did."), tier(4, None, errors={"m": "SKIP"}, name="medium")])
assert (c["lane_skip"], c["lane_review_agree"]) == (2, 0), c
# A real error ("died") is neither skip nor agree, and a tier with every lane SKIP after an answered tier is one agree.
c = score([tier(1, "d1", "Ok."), tier(2, "d1", errors={"a": "SKIP", "b": "SKIP"}, name="medium"),
           tier(3, "d3", errors={"m": "boom"})])
assert (c["lane_skip"], c["lane_review_agree"], c["lane_died"]) == (0, 1, 1), c
print("ok r34")
