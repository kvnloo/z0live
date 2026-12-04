# Latency gate

No z0live release may make a hill-climbed latency slower without a stated reason. The same code
(`voice-adapter/latency_gate.py`) runs at three points:

| Where | What it compares | On a regression |
|---|---|---|
| CI job `latency-gate` (every PR/push) | PR head vs its base, stub provider + stub login | job fails |
| `deploy/macos/release.sh` | candidate vs the **live** release (`voice-slots/release-<active>`), stub login **and** the real Hermes login helper with the slot's own login env | refuses to roll; `rolling_restart.py roll` also refuses any release without passing receipts (`~/.local/share/z0live/latency/receipts/<sha>/.latency-gate-{stub,real}.json`) measured against the current live release |
| after the roll (`latency_gate.py watch`, started by release.sh, one-shot, exits at its verdict or after 72 h) | the first real tek call on the new release vs the previous release's recent real calls | rolls back to the previous release (still pinned on the spare slot, so it is a start + route flip + drain) |

Override: a line `latency-regression-ok: <reason>` in a commit message in base..candidate or in the PR body.
The reason is stored in the receipt. An empty reason does not count.

CI and `release.sh` request `--axes callstart,lanes,ttfw`. The base owns the policy and the replay fixtures.
When the base predates a measurement, its gate must pass before the candidate's gate adds the new measurement.
Releases with no gate script use the candidate's gate.

## The call-start bench

`latency_gate.py bench --release DIR` imports DIR's own `mobile_live.py`. In release.sh it runs under DIR's venv.
It drives the phone's sequence against a local fake provider: `/_z0live/ready` first, then N rounds of
`GET status` and `POST session` with a real aiortc offer. It reads each call's own trace for:

- `start_to_signaling_s`: call.start → signaling.request (the 11-29 regression: 0.0 s → 4.5–14.8 s)
- `start_to_negotiated_s`: call.start → call.negotiated (the phone gets its SDP answer)
- `start_to_provider_ready_s`: call.start → the provider's `session.started` reaching the adapter (control-plane
  talk-ready: both peers connected, the startup context flushed)
- `status_s`, `session_post_s`: what the phone waits for
- `pre_turn_context_events`, `pre_turn_context_bytes`: data-channel appends the primary leg sends before the caller's
  first turn, and their UTF-8 text bytes (trace `context.sent`, turn 0). Server-side instructions
  (`signaling.session`, `session.update`) don't count. Compared as the worst case over all bench calls, not the
  median: c6496b8 re-delivers the environment once or twice after negotiation at random (13 or 16 appends for the
  same code).

**Control plane, not audible voice.** None of these axes is "first speech → first audible reply". Signaling, provider
ready and unmute can all be fast while the caller hears nothing (tek, 12:00:12 S25 trace: both peers connected
1.5 s after tap, first adapter-outbound energy 18.9 s after tap). Release evidence reports the two separately:

| | What it is | Where it is gated |
|---|---|---|
| control-plane talk-ready | the axes above | CI + release.sh (deterministic), post-roll watcher |
| first speech → first audible reply | provider-decoded audio after the caller's first turn | **not in CI**: provider responses are not deterministic. It's a separate real-audio check (t_b940a112 `first-reply-boundary.py`, paired base/candidate runs). The deterministic guard for its known cause is the context budget below. |

**Pre-first-turn context budget** (`BUDGET`): ≤ 2 appends, ≤ 1,000 bytes (poteto, t_cc327b33). Evidence, t_b940a112:
on real GPT-Live, c6496b8 sent 28 startup appends (12.8 KB) and 0/5 synthetic first turns got decoded reply energy.
With no large initial burst, 5/5 did, at 3.1–3.4 s. The budget is a ratchet. While the live release is within it,
a candidate must stay within it. While the live release is over it (c6496b8: 16 / 7,301 in the bench), a candidate
may not grow, so unrelated releases aren't blocked before the fix lands.

Stub login: a fake Hermes whose `hermes_bootstrap` import costs 1.0 s, standing in for the measured 5 s. The
release's real `openai_login.py` still runs as a subprocess, and `CODEX_HOME` points at a fixture for pre-c3c2036
releases. Any release that logs in on the call path pays at least 1 s, so the result does not depend on the host.
Margins are `base × 1.25 + 0.15 s` for signaling, and +0.25 s for the other axes (real login: +0.5 / +0.75 s).

Measured on the Studio's real release dirs (stub login, medians, seconds):

| release | signaling | talk-ready | status | gate vs b27b8b7 (live before 09:35) |
|---|---|---|---|---|
| b27b8b7 | 0.008 | 0.015 | 0.001 | — |
| c3c2036 | 1.18 | 1.19 | 1.18 | **refused** |
| 9352ebb | 1.20 | 1.21 | 1.12 | **refused** |
| 391d857 | 0.009 | 0.017 | 0.001 | pass (also passes vs 9352ebb) |
| c6496b8 | 0.012 | 0.019 | 0.001 | pass vs 391d857 |
| 867ae85 (poteto, t_cc327b33) | 0.0105 | 0.021 | 0.001 | pass vs c6496b8; context 16 → **1** append, 7,301 → **463** B (within budget); real login: 18 → 1, 8,252 → 463 |

With the real login helper, 9352ebb's signaling median was 8.9 s and 391d857's was 0.011 s. c3c2036 could not log
in at all with the slot's env: it reads only `Z0LIVE_OPENAI_HERMES_PROFILE`, and the slot sets
`Z0LIVE_PRIMARY_HOST_PROFILE`. That is consistent with the rollback to b27b8b7 a minute after it shipped.

The post-roll watcher, replayed on the real 11-29 traces:

- 9352ebb (rolled 09:49): its first call, 09:58:51, had signaling at 6.37 s (limit 0.51 s) and unmute at 7.54 s
  (limit 2.0 s). Verdict: **rollback**. It would have fired roughly 10 minutes after the deploy, about 1 h 50 min
  before the manual fix.
- 391d857 (rolled 11:46): its first call, 12:00:12, had signaling at 0.013 s and unmute at 0.998 s. Verdict: keep.

The watcher also compares pre-first-turn context: real calls carry chat and brief context the bench doesn't
(28–37 appends, 17–24 KB on 11-29). The margins are +3 appends and +2 KB over the old release's largest recent call.
On 9352ebb's first call it read 30 appends / 14.2 KB against b27b8b7's max of 16, so that is also a rollback.

## Why nothing caught 11-29 (root cause)

1. **The tests stubbed out the slow code.** The voice integration tests (`IntegrationTests`, the rolling-restart test) patch `codex_headers` to return a
   header at once, so the new per-call login spawn never ran on a timed path in CI. No test or CI job timed
   call start at all.
2. **The hill climb's rubric never measures call start.** `call_rubric.py` scores per-turn time to first word
   (user turn.done → audio), delegation answers, lanes and so on. call.start → signaling and → unmute are not in
   any of its 15 metrics. A 5–15 s start delay comes *before* the first turn, so `ttfw_p50_s` stayed at 0.46 s, and
   the 10:35 wake even logged the new calls as better ("ttfw_p90 4.04").
3. **The hill climb only runs after the fact, and only judges its own deploys.** It is an hourly cron on real
   call traces. It measures and rolls back only releases it deployed itself (`deploys.jsonl`). The 10:35 wake
   saw the rev change and recorded "rev changed by another workstream, not tek-intel". Nothing runs on a
   release *candidate*.
4. **release.sh had no gate.** It built and rolled any commit. The rolling restart checks only that the new
   slot answers `/_z0live/ready`, which a slow login still passes.

Also fixed here: older `rolling_restart.py` copies probed the active slot's `/_z0live/ready` with a 2 s timeout.
That endpoint runs the login helper (5–15 s on 9352ebb), so release.sh failed at random with "Active slot N is not
ready" (11-29 11:4x and 11:57; a retry worked). The roller now waits up to 30 s on `/health`. release.sh now runs the
candidate's own roller instead of the invoking checkout's possibly stale copy.

## Hill-climbed axes and their gates

| Axis | Hill climb | Pre-merge / pre-deploy gate | Post-roll gate |
|---|---|---|---|
| Call start: signaling, talk-ready, status (this doc) | none until now | **yes** (`latency_gate.py gate`) | **yes** (`watch`: signaling, unmute) |
| Pre-first-turn context (appends, bytes) | none (found by t_b940a112's real-audio repro) | **yes** (budget ratchet + margin) | **yes** (`watch`) |
| First speech → first audible reply | `z0live-intel-climb` ttfw is per turn and adapter-side only | not deterministic: real-audio paired check (t_b940a112), not CI | not yet |
| Voice turn TTFW (`ttfw_p50_s` ≤ 1.0, p90) | `z0live-intel-climb` (rubric, real calls) | adapter-only `turn_to_audio_s` replay | not yet; its rubric gate is post-hoc and only for its own deploys |
| Lane / delegation answer latency (`deleg_first_answer_p50_s`) | `z0live-intel-climb` (rubric, real calls) | `deleg_first_answer_s` replay | not yet |
| TV view switch latency | **not measured anywhere.** The TV climb (O1) scores views visually 0–10; atlas-engine-tv has no switch timing | needs a bench first | needs a trace event first |

The comparator (`compare`), the override rule, receipts and the watcher's rollback are axis-agnostic. Adding an axis
means one bench that emits `samples` and one `AXES` entry. The open rows are separate cards.

## Offline answer replays

`latency_gate.py bench --release DIR --axis lanes` and `--axis ttfw` emit per-call samples in seconds.
Both import `DIR`'s adapter in a fresh process. They use a temporary home and do not use the host's login,
even during `gate --login real`.

- `deleg_first_answer_s` uses the answerable cases from `bench/lane-replay-synthetic.json`. A stub conductor
  publishes a verified card after 50 ms. A stub Hermes returns the fixture answer after 6 s. The stub leaves the
  card eligible to speak rather than reserving the request for Hermes. The release keeps its own card polling,
  batching, and speech rules. The probe measures from `delegation.start` to the first `delegation.first_sentence`,
  `lanes.card_spoken`, or `delegation.done` for that request. Limit: base median × 1.25 + 0.10 s.
- The TTFW replay sends a loud frame and then silence through the input `AudioBridge`. The stub sends `turn.done`
  60 ms after silence passes through. It supplies a reply frame after another 40 ms. The probe counts only audio
  that survives the release's outbound `AudioBridge`.
- `turn_to_audio_s` starts at `turn.done` and subtracts the stub's 40 ms reply wait. Limit: base median × 1.25 + 0.075 s.
- `speech_end_to_audio_p95_s` starts at the source's switch to silence and includes the stub's waits. Limit:
  base nearest-rank p95 × 1.25 + 0.10 s. `no_reply_rate` counts attempts with no audible frame within 1 s;
  the limit is zero. Missed replies remain in that denominator and are excluded from the latency percentile.
  These CI measurements do not test actual GPT-Live turn detection, inference, or S25 playback.
