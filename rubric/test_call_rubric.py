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


# ---- R22: cover rule, ambient turns and claim proof set are scored; raw fields stay -------------------------------
def span(start, end):
    return {"ev": "audio.off", "dir": "output", "wall": W + end, "t": end, "at": end, "span": end - start}


def asst_done(wall, text):
    return {"ev": "rx", "type": "turn.done", "wall": wall, "t": wall - W,
            "event": {"turn": {"role": "assistant", "transcript": text}}}


def ev_at(name, wall, **extra):
    return {"ev": name, "wall": W + wall, "t": wall, **extra}


# 5. Covered turn: the reply was already playing at turn.done (span 8..12 holds 10), the next audio is its tail at +13.
#    ttfw_s stays the raw 3.0; the scored series is 0.0; uncovered turn-split stall keeps its full 5.0.
c = score([span(8, 12), user_done(W + 10), audio(W + 13, "output"), span(13, 14),
           user_done(W + 30), audio(W + 35, "output")])
assert [round(x, 2) for x in c["ttfw_s"]] == [3.0, 5.0], c
assert [round(x, 2) for x in c["ttfw_scored_s"]] == [0.0, 5.0] and c["ttfw_covered"] == 1, c
agg = call_rubric.aggregate([c])
assert agg["ttfw_p90_raw_s"] == 5.0 and agg["ttfw_p90_s"] == 5.0 and agg["ttfw_covered_turns"] == 1, agg

# 5b. 111420 T30 shape: the previous reply was cut ("or") and its span ended before turn.done, next audio is 5 s later.
c = score([audio(W + 5, "output"), span(5, 7), user_done(W + 10), audio(W + 15, "output"), user_done(W + 40)])
assert c["ttfw_scored_s"] == c["ttfw_s"] and abs(c["ttfw_scored_s"][0] - 5.0) < 1e-6 and c["ttfw_covered"] == 0, c

# 5c. A real slow tail is not hidden: without cover spans nothing is zeroed, the 6 s stall stays in the scored series
#     and reaches p90 once it is 2 of 10 turns.
turns = [user_done(W + 10 * i) for i in range(1, 11)]
outs = [audio(W + 10 * i + 0.3, "output") for i in range(1, 9)] + [audio(W + 96, "output"), audio(W + 106, "output")]
c = score(turns + outs)
assert c["ttfw_covered"] == 0 and max(c["ttfw_scored_s"]) == 6.0 and c["ttfw_scored_s"] == c["ttfw_s"], c
assert call_rubric.aggregate([c])["ttfw_p90_s"] == 6.0, call_rubric.aggregate([c])

# 6. user.ambient turn (listen mode): excluded from the scored ttfw, silent count and reaction text checks; raw kept.
amb = [user_done(W + 10), ev_at("user.ambient", 10.01, turn_id=1), audio(W + 310, "output"),
       user_done(W + 320), ev_at("user.reaction", 320.01, turn_id=2), audio(W + 320.4, "output"), user_done(W + 400)]
c = score(amb)
assert c["ambient_turns"] == 1 and len(c["ttfw_s"]) == 2 and abs(c["ttfw_s"][0] - 300.0) < 1e-6, c
assert len(c["ttfw_scored_s"]) == 1 and abs(c["ttfw_scored_s"][0] - 0.4) < 1e-6, c
assert call_rubric.aggregate([c])["ambient_turns"] == 1
# ... a turn.done with a user.reaction is never ambient, and an ambient turn with no reply is not a missed reply
c = score([user_done(W + 10), ev_at("user.ambient", 10.01, turn_id=1), user_done(W + 30), ev_at("user.reaction", 30.01, turn_id=2)])
assert c["ambient_turns"] == 1 and c["turns_no_audio"] == 1 and c["turns_no_audio_raw"] == 2, c
agg = call_rubric.aggregate([c])
assert agg["turns_no_audible_reply_pct"] == 100.0 and agg["turns_no_audible_reply_raw_pct"] == 100.0, agg

# 7. Claim proof set: delegation.done 25 s before the speech start (span 45..60, turn.done 60) grounds the claim
#    (30 s lookback from speech start). The raw rule is kept for transparency.
claim = asst_done(W + 60, "I opened a task to build it. It's done.")
c = score([ev_at("delegation.done", 20, did="d1"), span(45, 60), claim])
assert c["claims"] == 1 and c["unproven_claims"] == 0 and c["unproven_claims_raw"] == 1, c
# lanes.card_spoken proves too
c = score([ev_at("lanes.card_spoken", 40), span(45, 60), claim])
assert c["unproven_claims"] == 0 and c["unproven_claims_raw"] == 1, c
# a proof event more than 30 s before the speech started, or none at all, stays unproven
c = score([ev_at("delegation.done", 10, did="d1"), span(45, 60), claim])
assert c["claims"] == 1 and c["unproven_claims"] == 1, c
c = score([span(45, 60), claim])
assert c["unproven_claims"] == 1 and c["unproven_claims_raw"] == 1, c
# the old proof events still prove inside their window (nothing got stricter)
c = score([ev_at("delegation.start", 50, did="d1"), span(45, 60), claim])
assert c["unproven_claims"] == 0 and c["unproven_claims_raw"] == 0, c
agg = call_rubric.aggregate([score([ev_at("delegation.done", 20, did="d1"), span(45, 60), claim])])
assert agg["unproven_claims_per_10_claims"] == 0.0 and agg["unproven_claims_raw_per_10_claims"] == 10.0, agg
assert call_rubric.speech_start([], 60) == 60 and call_rubric.speech_start([(45, 60)], 60) == 45
assert all(m not in ("ttfw_covered_turns", "ambient_turns") for m, _, _ in call_rubric.TARGETS)
print("ok r22")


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
            [spk(12), skipped(9, "d1", "background_owns")],
            [spk(5, "d2"), skipped(9, "d1", "background_owns")],
            [spk(5), ev_at("delegation.dropped_after_close", 6, did="d1"), skipped(9, "d1", "background_owns")],
            [spk(5), skipped(9, "d1", "background_owns"), ev_at("delegation.failed", 10, did="d1")]):
    c = score(evs)
    assert c["cards_covered"] == 0 and c["cards_stale"] == 1, (evs, c)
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
