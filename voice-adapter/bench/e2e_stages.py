"""Speech-end -> first-audio, per stage, from z0live call traces (mobile_live.py JSONL).

usage: e2e_stages.py [--last N] [--json OUT] TRACE_OR_DIR ...

Per user turn (provider turn.done role=user), all times from trace `t` (adapter clock):
  speech_end   last mic `audio.off` (its `at`, i.e. energy end, hangover removed) at/before the commit
  vad          speech_end -> provider commits the user turn (turn.done role=user)  [provider endpointing]
  stt          speech_end -> last input_transcript.added at/before commit            [transcript final]
  routing      commit -> assistant turn.created / delegation.created / status.answer (first after commit)
  first_token  speech_end -> first assistant output_transcript.added after speech_end
  first_token  (cascade) first LLM token
  tts_first    speech_end -> first TTS PCM chunk (`tts.first_pcm`, cascade engines only; may be silent)
  first_audio  speech_end -> first output `audio.on` after speech_end  (first audible byte sent to the phone)
gpt-live is speech-to-speech: STT, model and TTS run inside one provider turn, so `stt`, `first_token`
and `first_audio` are provider-side milestones, not separate services. Turns with no assistant audio
before the next user commit are counted as `no_reply` and excluded from the percentile (reported).
"""
import json
import sys
from pathlib import Path


def load(path):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def pct(vals, q):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    # nearest-rank
    import math
    k = max(1, math.ceil(q * len(vals)))
    return round(vals[k - 1], 3)


def turns_of(path):
    rows = load(path)
    if not rows:
        return []
    head = rows[0]
    mic_off = [r.get("at", r["t"]) for r in rows if r["ev"] == "audio.off" and r.get("dir") == "input"]
    spk_on = [r["t"] for r in rows if r["ev"] == "audio.on" and r.get("dir") == "output"]
    late = [(r["t"], r["ms"]) for r in rows if r["ev"] == "mic.late"]  # local arm: paced mic loop ran late
    rx = [r for r in rows if r["ev"] == "rx" and r.get("src") == "provider"]
    commits = [r["t"] for r in rx if r.get("type") == "turn.done"
               and ((r.get("event") or {}).get("turn") or {}).get("role") == "user"]
    out = []
    for i, r in enumerate(rx):
        turn = (r.get("event") or {}).get("turn") or {}
        if r.get("type") != "turn.done" or turn.get("role") != "user":
            continue
        commit = r["t"]
        nxt = next((c for c in commits if c > commit), float("inf"))
        ended = [o for o in mic_off if o <= commit + 0.05]
        eos = ended[-1] if ended else None
        rec = {"trace": Path(path).name, "rev": head.get("rev"), "engine": head.get("engine"),
               "t": commit, "text": (turn.get("transcript") or "")[:120]}
        if eos is None:
            rec["skip"] = "no_mic_end"
            out.append(rec)
            continue
        prev = max((c for c in commits if c < commit), default=float("-inf"))
        route = next((x["t"] for x in rows if x["t"] >= commit and (
            (x["ev"] == "rx" and x.get("type") in ("turn.created", "delegation.created")
             and (x.get("type") == "delegation.created"
                  or ((x.get("event") or {}).get("turn") or {}).get("role") == "assistant"))
            or x["ev"] in ("status.answer", "delegation.start"))), None)
        tok = next((x["t"] for x in rx if x.get("type") == "output_transcript.added" and x["t"] >= eos), None)
        aud = next((a for a in spk_on if a >= eos - 0.05), None)
        # transcript final: the last input transcript of this turn, before its audio (a cascade transcribes
        # after the commit; gpt-live before it)
        stt = max((x["t"] for x in rx if x.get("type") == "input_transcript.added"
                   and prev < x["t"] <= max(commit + 0.01, aud if aud is not None and aud <= nxt else commit)),
                  default=None)
        tts = next((x["t"] for x in rows if x["ev"] == "tts.first_pcm" and x["t"] >= commit), None)
        if not rec["text"] and stt is not None:  # a cascade commits before it transcribes
            rec["text"] = next(((x.get("event") or {}).get("item") or {}).get("text", "")[:120] for x in rx
                               if x["t"] == stt and x.get("type") == "input_transcript.added")
        if aud is None or aud > nxt:
            rec["skip"] = "no_reply"
            rec["vad"] = round(commit - eos, 3)
            out.append(rec)
            continue
        stall = max((ms for t, ms in late if eos - 0.3 <= t <= aud), default=0)
        if stall:  # a late mic loop compresses silence on the adapter clock: flag it, it can flatter vad
            rec["mic_late_ms"] = stall
        rec.update(vad=round(commit - eos, 3),
                   stt=round(stt - eos, 3) if stt is not None else None,
                   routing=round(route - commit, 3) if route is not None and route <= aud + 5 else None,
                   first_token=round(tok - eos, 3) if tok is not None and tok <= nxt else None,
                   tts_first=round(tts - eos, 3) if tts is not None and tts <= aud else None,
                   first_audio=round(aud - eos, 3),
                   commit_to_audio=round(aud - commit, 3))
        out.append(rec)
    return out


STAGES = ("vad", "stt", "routing", "first_token", "tts_first", "commit_to_audio", "first_audio")


def summary(turns):
    ok = [t for t in turns if "skip" not in t]
    s = {"turns_total": len(turns), "measured": len(ok),
         "no_reply": sum(1 for t in turns if t.get("skip") == "no_reply"),
         "no_mic_end": sum(1 for t in turns if t.get("skip") == "no_mic_end")}
    for k in STAGES:
        v = [t.get(k) for t in ok if t.get(k) is not None]
        s[k] = {"n": len(v), "p50_ms": None if not v else int(pct(v, .5) * 1000),
                "p95_ms": None if not v else int(pct(v, .95) * 1000)}
    s["mic_late_over_60ms"] = sum(1 for t in ok if t.get("mic_late_ms", 0) > 60)
    s["target"] = "first_audio p50<=800ms and p95<=1500ms"
    fa = s["first_audio"]
    s["meets_target"] = bool(fa["n"] >= 50 and fa["p50_ms"] <= 800 and fa["p95_ms"] <= 1500)
    return s


def main(argv):
    last = int(argv[argv.index("--last") + 1]) if "--last" in argv else None
    out = argv[argv.index("--json") + 1] if "--json" in argv else None
    skip = {i + 1 for i, a in enumerate(argv) if a in ("--last", "--json")}
    paths = []
    for i, a in enumerate(argv):
        if a.startswith("--") or i in skip:
            continue
        p = Path(a)
        paths += sorted(p.rglob("*.jsonl")) if p.is_dir() else [p]
    paths.sort(key=lambda p: (p.parent.name, p.name))
    turns = [t for p in paths for t in turns_of(p)]
    measured = [t for t in turns if "skip" not in t]
    window = measured[-last:] if last else measured
    if last and window:
        # report the skipped turns that fall inside the same consecutive window too
        first = window[0]
        idx = turns.index(first)
        turns_window = turns[idx:]
    else:
        turns_window = turns
    print(f"{'trace':58s} {'rev':12s} " + " ".join(f"{k:>12s}" for k in STAGES) + "  text")
    for t in turns_window:
        vals = " ".join(f"{(str(int(t[k]*1000)) if t.get(k) is not None else '-'):>12s}" for k in STAGES)
        print(f"{t['trace'][:58]:58s} {str(t['rev'])[:12]:12s} {vals}  {t.get('skip','')} {t['text'][:60]!r}")
    s = summary(turns_window)
    s["window"] = {"last_measured": last, "first": window[0]["trace"] if window else None,
                   "last": window[-1]["trace"] if window else None,
                   "revs": sorted({str(t["rev"]) for t in window})}
    print(json.dumps(s, indent=1))
    if out:
        Path(out).write_text(json.dumps({"summary": s, "turns": turns_window}, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
