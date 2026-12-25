#!/usr/bin/env python3 -I
"""z0live call rubric (S3): intelligent + fast + in flow, scored from real call traces. stdlib only.

Only calls from the configured profile are scored. Output excludes transcripts and stays local.

  call_rubric.py [--root DIR] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--profile NAME] [--json] [--per-call]
                [--from-wall EPOCH] [--before-wall EPOCH] [--rev ADAPTER_REV] [--min-user-turns N]
Stopgap until bench/call_scorecard.py (O3) lands; the metric names are the rubric contract (see RUBRIC.md).
"""
import argparse, difflib, glob, json, math, os, re, statistics, sys

CLAIM = re.compile(r"\b(i'?ll\s+(start|kick|run|launch|get\s+(that|it)\s+going)|i'?m\s+(starting|kicking|running|launching)|"
                   r"(started|kicked\s+off|launched|running\s+it|on\s+it|it'?s\s+(running|started|done)|done|finished|approved))\b", re.I)
COMPLAIN = re.compile(r"\b(i\s+(already|just)\s+(said|told|asked)|i\s+said|again\b|that'?s\s+(not|wrong)|you\s+(didn'?t|never|forgot|keep)|"
                      r"didn'?t\s+(start|work|run|happen)|nothing\s+(happened|started)|how\s+many\s+times|stop\s+(saying|giving|telling)|"
                      r"still\s+(not|no|nothing))", re.I)


CARRY_S = 6.0  # reply audio this long before a user turn.done still belongs to that turn (provider finalizes late)
PROOF_LOOKBACK_S, PROOF_AHEAD_S = 30.0, 90.0  # a claim is proven by an event this far before its speech start / after its end
PROOF_EVENTS = ("delegation.start", "delegation.background", "delegation.receipt", "delegation.done",
                "lanes.tier", "lanes.card_spoken")


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    return round(xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))], 2)


def load(path):
    out = []
    for line in open(path, errors="replace"):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def trace_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def start_metrics(ev):
    start = next((e for e in ev if e.get("ev") == "call.start"), {})
    t0, wall = start.get("t"), start.get("wall")
    signaling = next((e.get("t") for e in ev if e.get("ev") == "signaling.request"), None)
    unmute = next((e.get("t") for e in ev if e.get("ev") == "rx"
                   and e.get("type") == "session.input_audio.unmute"), None)

    def elapsed(t):
        return round(t - t0, 3) if trace_number(t0) and trace_number(t) and t >= t0 else None

    return {"start_wall": wall if trace_number(wall) else None,
            "start_signaling_s": elapsed(signaling), "start_unmute_s": elapsed(unmute)}


def aggregate_start(calls):
    out = {}
    for axis in ("signaling", "unmute"):
        values = sorted(c[f"start_{axis}_s"] for c in calls if c[f"start_{axis}_s"] is not None)
        # Nearest rank: keep the slowest sample in a window of fewer than 10 calls.
        out[f"call_start_{axis}_p90_s"] = values[math.ceil(0.9 * len(values)) - 1] if values else None
        out[f"call_start_{axis}_samples"] = len(values)
    return out


def is_user_done(e):
    return e.get("ev") == "rx" and e.get("type") == "turn.done" and (e.get("event", {}).get("turn", {}).get("role") == "user")


def ambient_turns(ev):
    """One bool per user turn.done, in order: True when the trace marks that turn user.ambient (listen mode banter).
    The adapter emits user.ambient or user.reaction right after each user turn.done; the first one decides."""
    flags, pending = [], None
    for e in ev:
        if is_user_done(e):
            flags.append(False)
            pending = len(flags) - 1
        elif pending is not None and e.get("ev") in ("user.ambient", "user.reaction"):
            flags[pending] = e["ev"] == "user.ambient"
            pending = None
    return flags


def output_spans(ev):
    """Wall intervals (start, end) of the agent's output audio, from audio.off (at = end in trace seconds, span = length)."""
    base = ev[0].get("wall") - ev[0].get("t") if trace_number(ev[0].get("wall")) and trace_number(ev[0].get("t")) else None
    if base is None:
        return []
    return [(base + e["at"] - e["span"], base + e["at"]) for e in ev
            if e.get("ev") == "audio.off" and e.get("dir") == "output" and trace_number(e.get("at"))
            and trace_number(e.get("span")) and e["span"] >= 0]


def speech_start(spans, end_wall):
    """When the speech that ended at end_wall (an assistant turn.done) began: the start of the output span that ends
    closest to it, within CARRY_S after. Falls back to end_wall when no span is recorded."""
    near = [(abs(s1 - end_wall), s0) for s0, s1 in spans if s0 <= end_wall <= s1 + CARRY_S or end_wall - CARRY_S <= s1 <= end_wall]
    return min(near)[1] if near else end_wall


def score_call(path):
    ev = load(path)
    if not ev or ev[0].get("ev") != "call.created":
        return None
    prof = ev[0].get("profile")
    closed = [e for e in ev if e.get("ev") == "call.closed"]
    secs = (closed[-1].get("seconds") if closed else None) or (ev[-1]["t"] if ev else 0)
    users = [e for e in ev if e.get("ev") == "rx" and e.get("type") == "turn.done"
             and (e.get("event", {}).get("turn", {}).get("role") == "user")]
    assist = [e for e in ev if e.get("ev") == "rx" and e.get("type") == "turn.done"
              and (e.get("event", {}).get("turn", {}).get("role") == "assistant")]
    audible = [e["wall"] for e in ev if e.get("ev") == "audio.on" and e.get("dir") == "output"]
    heard = [e["wall"] for e in ev if e.get("ev") == "audio.on" and e.get("dir") == "input"]
    ambient = ambient_turns(ev)  # user.ambient: banter among the people in the room, no reply expected (listen mode)
    spans = output_spans(ev)  # wall intervals of the agent's output audio, from audio.off (at - span .. at)
    ttfw, silent, carry, ttfw_own = [], 0, 0, []
    ttfw_scored, covered_n, silent_raw = [], 0, 0
    for i, u in enumerate(users):
        w0 = u["wall"]
        w1 = users[i + 1]["wall"] if i + 1 < len(users) else 1e18
        nxt = [a for a in audible if w0 <= a < w1]
        # Cover rule (scored): the agent's output audio was already playing when this turn.done landed, so the provider
        # finalised the caller's turn late and the "next audio" is the tail of a reply that began earlier. Time to first
        # word is not later than the turn.done itself. A turn.done outside any output span (a turn-split stall) is not covered.
        covered = any(s0 <= w0 <= s1 for s0, s1 in spans)
        if nxt:
            ttfw.append(nxt[0] - w0)  # raw contract field: every turn, no cover rule, no ambient skip
            if not ambient[i]:
                ttfw_scored.append(0.0 if covered else nxt[0] - w0)
                covered_n += covered
            # Diagnostic only (ttfw_s keeps the rubric contract): this turn's reply was already audible before its
            # turn.done arrived (it began after the caller's last onset since the previous user turn, so it is not
            # the previous reply) and the caller spoke again before nxt[0], so nxt[0] answers a later utterance.
            w_prev = users[i - 1]["wall"] if i else float("-inf")
            last_in = max((x for x in heard if w_prev < x <= w0), default=None)
            early = last_in is not None and any(last_in < a < w0 and a >= w0 - CARRY_S for a in audible)
            if early and any(w0 + 0.3 < x < nxt[0] for x in heard):
                carry += 1
            else:
                ttfw_own.append(nxt[0] - w0)
        elif any(w0 - CARRY_S <= a < w1 for a in audible):
            pass  # reply audio began just before the user turn.done wall (carry-over), not silence
        else:
            silent_raw += 1
            silent += 0 if ambient[i] else 1  # ambient talk is not a missed reply
    n_ambient = sum(ambient)
    # delegated requests
    starts = {e["did"]: e for e in ev if e.get("ev") == "delegation.start"}
    answered = {}
    for e in ev:
        if e.get("ev") in ("delegation.done", "lanes.card_spoken", "delegation.first_sentence") and e.get("did") in starts:
            answered.setdefault(e["did"], e["wall"] - starts[e["did"]]["wall"])
    unanswered = [d for d in starts if d not in answered]
    dsecs = list(answered.values())
    tiers = [e for e in ev if e.get("ev") == "lanes.tier"]
    # A tier SKIP is a failure to answer, except a review-agree SKIP: the REVIEW prompt (tiers.py) tells a slower tier
    # to reply exactly SKIP when it agrees with an answer an earlier tier of the same request already produced.
    skip = agree = 0
    answered_dids = set()
    for e in tiers:
        if e.get("text"):
            answered_dids.add(e.get("did"))
        elif "SKIP" in json.dumps(e.get("errors") or {}):
            if e.get("did") is not None and e.get("did") in answered_dids:
                agree += 1
            else:
                skip += 1
    died = sum(1 for e in tiers if not e.get("text") and e.get("errors") and "SKIP" not in json.dumps(e["errors"]))
    count = lambda n: sum(1 for e in ev if e.get("ev") == n)
    # card_skipped reason=earlier is not a drop: say_earlier_cards speaks those lanes later (lanes.card_earlier_spoken).
    # Count a lane as stale only if it was skipped for another reason, or skipped as earlier and never spoken.
    nl = lambda e: len(e.get("lanes") or [1])
    earlier_skipped = sum(nl(e) for e in ev if e.get("ev") == "lanes.card_skipped" and e.get("reason") == "earlier")
    earlier_spoken = sum(len(e.get("lanes") or []) for e in ev if e.get("ev") == "lanes.card_earlier_spoken")
    # reason=background_owns is the one-voice-per-ask rule (mobile_live.background_owns): the ask's delegation speaks the
    # answer and the lane card is not read a second time. It is covered, not stale, only when that delegation's answer
    # reached the voice (delegation.spoken, mobile_live.hermes_answer) at or before the skip. A bare delegation.done is
    # not enough (it can be closed, dropped or silenced), so traces without delegation.spoken stay stale.
    spoken_at = {}
    for e in ev:
        if e.get("ev") == "delegation.spoken" and e.get("did") is not None:
            spoken_at.setdefault(e["did"], e.get("wall", 0))
    gone = {e.get("did") for e in ev if e.get("ev") in ("delegation.dropped_after_close", "delegation.failed", "delegation.refused")}
    is_cover = lambda e: (e.get("reason") == "background_owns" and e.get("did") in spoken_at and e.get("did") not in gone
                          and spoken_at[e["did"]] <= e.get("wall", 0))
    covered = sum(nl(e) for e in ev if e.get("ev") == "lanes.card_skipped" and is_cover(e))
    stale = sum(nl(e) for e in ev if e.get("ev") == "lanes.card_skipped" and e.get("reason") != "earlier" and not is_cover(e)) + max(0, earlier_skipped - earlier_spoken)
    spoken_cards = count("lanes.card_spoken") + min(earlier_skipped, earlier_spoken)
    status = count("delegation.receipt") + count("delegation.progress") + count("delegation.cap") + count("delegation.status_deferred")
    dropped = count("floor.delegation_dropped") + count("delegation.refused") + count("delegation.failed")
    # unproven claims: assistant text claims an action, but no delegation/lane/receipt event backs it. Proof events are
    # PROOF_EVENTS inside [speech start - 30 s, turn end + 90 s]. The speech start is the output span that ends at the
    # turn.done: a long reply that grounds itself in an answer already delivered is measured from when it was said.
    # unproven_raw keeps the earlier rule (proof set without delegation.done / lanes.card_spoken, [turn end - 15, + 90]).
    proof_w = [e["wall"] for e in ev if e.get("ev") in PROOF_EVENTS]
    raw_w = [e["wall"] for e in ev if e.get("ev") in ("delegation.start", "delegation.background", "delegation.receipt", "lanes.tier")]
    claims = unproven = unproven_raw = 0
    for a in assist:
        t = a["event"]["turn"].get("transcript") or ""
        if CLAIM.search(t):
            claims += 1
            began = speech_start(spans, a["wall"])
            if not any(began - PROOF_LOOKBACK_S <= w <= a["wall"] + PROOF_AHEAD_S for w in proof_w):
                unproven += 1
            if not any(a["wall"] - 15 <= w <= a["wall"] + 90 for w in raw_w):
                unproven_raw += 1
    # repeats + complaints
    texts = [(u["wall"], (u["event"]["turn"].get("transcript") or "").lower()) for u, amb in zip(users, ambient) if not amb]
    repeats = 0
    for i, (w, t) in enumerate(texts):
        if len(t.split()) < 4:
            continue
        if any(w - 600 <= w2 < w and len(t2.split()) >= 4 and difflib.SequenceMatcher(None, t, t2).ratio() >= 0.7 for w2, t2 in texts[:i]):
            repeats += 1
    react = [e for e in ev if e.get("ev") == "user.reaction"]
    flag = lambda k: sum(1 for e in react if e.get(k))
    complaints = sum(1 for _, t in texts if COMPLAIN.search(t))
    barge = flag("barge_in")
    mins = max(secs / 60.0, 0.5)
    return {
        "file": os.path.basename(path), "day": path.split("/")[-2], "profile": prof, "rev": ev[0].get("rev"),
        **start_metrics(ev),
        "minutes": round(secs / 60, 1), "user_turns": len(users), "ambient_turns": n_ambient,
        "ttfw_s": ttfw, "ttfw_scored_s": ttfw_scored, "ttfw_covered": covered_n,
        "turns_no_audio": silent, "turns_no_audio_raw": silent_raw, "ttfw_carryover": carry, "ttfw_own_s": ttfw_own,
        "deleg": len(starts), "deleg_answer_s": dsecs, "deleg_unanswered": len(unanswered),
        "lane_tiers": len(tiers), "lane_skip": skip, "lane_review_agree": agree, "lane_died": died,
        "cards_spoken": spoken_cards, "cards_covered": covered, "cards_stale": stale,
        "status_lines": status, "status_per_min": round(status / mins, 2),
        "dropped": dropped, "claims": claims, "unproven_claims": unproven, "unproven_claims_raw": unproven_raw,
        "repeats": repeats, "complaints": complaints, "react_repeat": flag("repeat"),
        "react_correction": flag("correction"), "react_frustration": flag("frustration"),
        "barge_in": barge, "barge_per_min": round(barge / mins, 2),
    }


def aggregate(calls):
    n = lambda k: sum(c[k] for c in calls)
    mins = sum(c["minutes"] for c in calls) or 1
    tt = [x for c in calls for x in c["ttfw_scored_s"]]  # scored: cover rule applied, ambient turns skipped
    tt_raw = [x for c in calls for x in c["ttfw_s"]]  # raw: every turn, next audio after turn.done
    da = [x for c in calls for x in c["deleg_answer_s"]]
    turns = (n("user_turns") - n("ambient_turns")) or 1  # ambient (listen mode) turns expect no reply and no reaction
    return {
        "calls": len(calls), "minutes": round(mins, 1), "user_turns": n("user_turns"),
        "ttfw_p50_s": pct(tt, 50), "ttfw_p90_s": pct(tt, 90), "turns_no_audible_reply_pct": round(100 * n("turns_no_audio") / turns, 1),
        # diagnostics, not targets: ttfw samples whose reply was already audible before the user turn.done and whose
        # measured audio answers a later utterance, and the ttfw percentiles without them
        "ttfw_carryover_turns": n("ttfw_carryover"),
        # raw transparency fields for the scored metrics above
        "ttfw_p50_raw_s": pct(tt_raw, 50), "ttfw_p90_raw_s": pct(tt_raw, 90),
        "ttfw_covered_turns": n("ttfw_covered"), "ambient_turns": n("ambient_turns"),
        "turns_no_audible_reply_raw_pct": round(100 * n("turns_no_audio_raw") / (n("user_turns") or 1), 1),
        "unproven_claims_raw_per_10_claims": round(10 * n("unproven_claims_raw") / (n("claims") or 1), 1),
        "ttfw_p90_excl_carryover_s": pct([x for c in calls for x in c["ttfw_own_s"]], 90),
        "delegations": n("deleg"), "deleg_first_answer_p50_s": pct(da, 50), "deleg_first_answer_p90_s": pct(da, 90),
        "deleg_unanswered_pct": round(100 * n("deleg_unanswered") / (n("deleg") or 1), 1),
        "lane_skip_pct": round(100 * n("lane_skip") / ((n("lane_tiers") - n("lane_review_agree")) or 1), 1),
        "lane_review_agree": n("lane_review_agree"),
        "lane_died_pct": round(100 * n("lane_died") / (n("lane_tiers") or 1), 1),
        "cards_stale_pct": round(100 * n("cards_stale") / ((n("cards_stale") + n("cards_spoken") + n("cards_covered")) or 1), 1),
        "cards_covered": n("cards_covered"),
        "status_lines_per_min": round(n("status_lines") / mins, 2),
        "dropped_per_10_deleg": round(10 * n("dropped") / (n("deleg") or 1), 1),
        "unproven_claims_per_10_claims": round(10 * n("unproven_claims") / (n("claims") or 1), 1),
        "repeats_per_100_turns": round(100 * n("repeats") / turns, 1),
        "complaints_per_100_turns": round(100 * n("complaints") / turns, 1),
        "reaction_flags_per_100_turns": round(100 * (n("react_repeat") + n("react_correction") + n("react_frustration")) / turns, 1),
        "barge_in_per_min": round(n("barge_in") / mins, 2),
    }


# rubric targets: (metric, direction, target). A metric passes when it is on the right side of its target.
TARGETS = [
    ("call_start_signaling_p90_s", "<=", 0.5), ("call_start_unmute_p90_s", "<=", 2.0),
    ("ttfw_p50_s", "<=", 1.0), ("ttfw_p90_s", "<=", 2.5), ("turns_no_audible_reply_pct", "<=", 2.0),
    ("deleg_first_answer_p50_s", "<=", 20.0), ("deleg_unanswered_pct", "<=", 2.0),
    ("lane_skip_pct", "<=", 25.0), ("lane_died_pct", "<=", 2.0), ("cards_stale_pct", "<=", 10.0),
    ("status_lines_per_min", "<=", 0.5), ("dropped_per_10_deleg", "<=", 0.5),
    ("unproven_claims_per_10_claims", "<=", 0.0), ("repeats_per_100_turns", "<=", 3.0),
    ("complaints_per_100_turns", "<=", 3.0), ("reaction_flags_per_100_turns", "<=", 5.0), ("barge_in_per_min", "<=", 0.5),
]


def verdict(agg):
    rows = []
    for k, d, t in TARGETS:
        v = agg.get(k)
        ok = v is not None and (v <= t if d == "<=" else v >= t)
        rows.append({"metric": k, "value": v, "target": f"{d} {t}", "pass": ok})
    return rows


def configured_profile(trace_root):
    with open(os.path.join(os.path.dirname(os.path.abspath(trace_root)), 'rubric', 'profile')) as f:
        profile = f.read().strip()
    if not profile:
        raise ValueError('rubric/profile is empty')
    return profile


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.expanduser("~/.local/share/z0live/voice-traces"))
    ap.add_argument("--since", default="0000"); ap.add_argument("--until", default="9999")
    ap.add_argument("--from-wall", type=float, help="inclusive call.start wall time (Unix seconds)")
    ap.add_argument("--before-wall", type=float, help="exclusive call.start wall time (Unix seconds)")
    ap.add_argument("--profile", help="defaults to the profile in the data root's rubric/profile")
    ap.add_argument("--rev", help="exact call.created adapter rev, not the release SHA")
    ap.add_argument("--min-user-turns", type=int, default=1, help="minimum for turn metrics, not startup")
    ap.add_argument("--json", action="store_true"); ap.add_argument("--per-call", action="store_true")
    a = ap.parse_args(argv)
    if a.profile is None:
        try:
            a.profile = configured_profile(a.root)
        except (OSError, ValueError) as e:
            ap.error(str(e))
    if a.min_user_turns < 1:
        ap.error("--min-user-turns must be at least 1")
    calls, start_calls, scored = [], [], []
    for p in sorted(glob.glob(os.path.join(a.root, "*", "*.jsonl"))):
        d = p.split("/")[-2]
        if not (a.since <= d <= a.until):
            continue
        c = score_call(p)
        if not c or c["profile"] != a.profile or (a.rev is not None and c["rev"] != a.rev):
            continue
        wall = c["start_wall"]
        if a.from_wall is not None and (wall is None or wall < a.from_wall):
            continue
        if a.before_wall is not None and (wall is None or wall >= a.before_wall):
            continue
        has_start = wall is not None or c["start_signaling_s"] is not None or c["start_unmute_s"] is not None
        has_turns = c["user_turns"] >= a.min_user_turns
        if has_start:
            start_calls.append(c)
        if has_turns:
            calls.append(c)
        if a.per_call and (has_start or has_turns):
            scored.append(c)
    agg = ((aggregate(calls) if calls else {"calls": 0}) | aggregate_start(start_calls)
           if calls or start_calls else {})
    out = {"profile": a.profile, "range": [a.since, a.until], "aggregate": agg, "verdict": verdict(agg) if agg else [],
           "passes": sum(r["pass"] for r in verdict(agg)) if agg else 0, "of": len(TARGETS)}
    if a.per_call:
        out["calls"] = [{k: v for k, v in c.items() if k not in ("ttfw_s", "ttfw_scored_s", "ttfw_own_s", "ttfw_carryover", "deleg_answer_s")} | {
            "ttfw_p50_s": pct(c["ttfw_scored_s"], 50), "ttfw_p50_raw_s": pct(c["ttfw_s"], 50), "deleg_p50_s": pct(c["deleg_answer_s"], 50)}
            for c in scored]
    if a.json:
        print(json.dumps(out, indent=1))
    else:
        print(f"profile={a.profile} calls={agg.get('calls')} minutes={agg.get('minutes')} turns={agg.get('user_turns')}  rubric {out['passes']}/{out['of']}")
        for r in out["verdict"]:
            print(f"  {'ok  ' if r['pass'] else 'FAIL'} {r['metric']:34} {r['value']}  (target {r['target']})")
        for c in out.get("calls", []):
            print(" ", c)
    return 0


if __name__ == "__main__":
    sys.exit(main())
