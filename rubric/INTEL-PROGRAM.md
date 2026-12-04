# z0live intelligence hill climb

The cron `z0live-intel-climb` improves answer quality, time to first word, personalization, and prompt caching. Use the local complaint signal and call rubric to measure user experience. Device benchmarks belong to `z0live-research-scientist`.

## Objective (one number + gates)
`python3 -I ~/.local/share/z0live/rubric/call_rubric.py --since <7 days ago>` prints the 17-metric rubric on calls from the selected production profile. `history.jsonl` gets one snapshot per wake from `z0live-rubric-snapshot`.
Primary metrics (a lever must move one of these, measured on real calls AFTER it is deployed, or on a replay of real
traces BEFORE): deleg_first_answer_p50_s, ttfw_p90_s, turns_no_audible_reply_pct, deleg_unanswered_pct, lane_skip_pct,
cards_stale_pct, unproven_claims_per_10_claims, repeats_per_100_turns + reaction_flags_per_100_turns.
Do-not-regress gates: ttfw_p50_s <= 1.0, status_lines_per_min not up, hermes_cache_hit_pct not down (read / (read+write+uncached)).
Call-start gates: `call_start_signaling_p90_s <= 0.5` and `call_start_unmute_p90_s <= 2.0`. These time the first
signaling request and first input-audio unmute from call.start, not the first reply. Startup includes attempts with no
user turn. Each p90 uses nearest rank and has its own sample count; a missing endpoint is unmeasured, not zero or a pass.
A KEEP needs: pre-registered hypothesis, one change, a harness number beyond its noise band, tests green, and (for
claims about user experience) a later rubric window that moves. Offline bench wins alone are "KEEP(bench)", never "improved".

## Replay corpus: climbing when live calls are scarce
Few new calls is not a gate. Never exit with "no new calls, no lever" (12-01: 27 calls in 7 days gave 6 empty wakes).
When fewer than 20 calls arrived since the last KEEP, score the picked lever on a FROZEN replay corpus and continue:
- traces: ~/.local/share/z0live/voice-traces/2026-11-19 .. 2026-11-30 (about 1,650 files; 11-25..11-28 are the dense days).
  Freeze the set per lever and record its date range and file count in the ledger row.
- harnesses: voice-adapter/bench/call_scorecard.py --from 2026-11-19 --through 2026-11-30 (base vs lever on the same
  snapshot via --conductor/--lane-root), bench/lane_replay.py (+ lane-replay-synthetic.json), bench/take_fixture.py with
  fixtures/takes/*.jsonl, and bench/local_voice_replay.py for speech timing.
- noise band: run the base twice on the same frozen set. A lever must beat the base by more than the base-vs-base gap.
- the outcome on replay is KEEP(replay) or REVERT. That satisfies "a replay of production traces beats the base beyond its
  noise band" in Auto-deploy B; step A confirms on live calls as they arrive.
- free disk below 25 GiB blocks the DEPLOY only, never replay scoring or the PR.

## Every wake (ONE iteration, then stop)
1. Gates: no open call (lsof -nP -iTCP:9168 -sTCP:ESTABLISHED empty; newest voice-traces file older than 2 min) for anything touching
   the live stack. Lock ~/.local/share/z0live/rubric/lock (`<pid> <epoch>`): exit only if the pid is alive (`kill -0 <pid>`) AND the lock is < 90 min old; a dead pid or older lock is stale: delete it and go on. Remove the lock and your worktree (`git worktree remove --force`) at the end of every wake, also on failure. Studio free disk >= 40 GiB for local model
   work, otherwise only trace analysis + code (record why). Use the lab GPU only per research/PROGRAM.md "GPU rule" (idle, announce gpu-solo,
   cap 10 GB, never > 2 h). The GPU is HELD unless the heartbeat says stable. Never Codex ultrafast/service_tier;
   models: Claude 5.5 family, Codex newest (gpt-6.2-sol / -astra / gpt-6.1-terra) normal tier.
2. Read: this file, history.jsonl (trend), the ledger tail (~/.local/share/z0live/rubric/intel-ledger.tsv), research/heartbeat.md,
   CALL-FINDINGS.md in the active profile's `workspace/z0live-loop/`. Run call_rubric.py for the trailing window and per call (--per-call).
3. Pick the top lever from the ranked backlog (below) whose gate passes. Work in a worktree off origin/fix/chat-skip-subagent
   (`git worktree add ~/workspace/wt/intel-<id> -b exp/intel-<id> origin/fix/chat-skip-subagent` from the z0live checkout).
4. Implement, run `cd voice-adapter && .venv/bin/python -m unittest discover -s . -p 'test_*.py'` (symlink .venv from the main checkout, remove before commit;
   known failure: test_smol_answer_is_plain_and_driver_only_if_it_adds). Score on a replay of production traces when the lever is replayable (bench/call_scorecard.py
   or replay-fixtures), else on bench/suite. Push exp/intel-<id> and open a PR into fix/chat-skip-subagent. NEVER push main. Deploy ONLY per "Auto-deploy" below.
5. Append one row to intel-ledger.tsv: id, at, lever, rubric metric, before, after, noise band, outcome (KEEP(bench)|REVERT|NULL|BLOCKED), pr, receipts.
   Write heartbeat to intel-heartbeat.md (what changed, why, what failed, next move, 5 lines max). Report to the owner ONLY if a KEEP shipped to prod, a gate is stuck > 24 h, or step A calls for a regression notice.
6. Use the configured commit identity. The ledger module (voice-adapter/ledger.py, branch feat/ledger) may be used to open an item for each lever once it is on fix/chat-skip-subagent.
7. Privacy: the repository is public and research/ is mirrored. Keep call transcripts and user quotes out of Git, PRs, the ledger, and the heartbeat. Use counts and synthetic text only.

## Auto-deploy with rollback
These are the existing Studio conductor rules, not authorization to enable deployments on other hosts.
Each wake does step A (judge releases) BEFORE any new lever. `~/.local/share/z0live/rubric/deploys.jsonl` records intel's
own deploy events (`at`, `id`, `pr`, `sha`, `prev_sha`, `event`, `calls`, `before`, `after`, `why`); it establishes
ownership, not which releases to judge. For a `deployed` row also record `deploy_at` from that exact success line in
`deploy.log` (and `occurrence` when timestamp + SHA repeat), plus the pre-registered `metric` and numeric `noise_band`.
Without an unambiguous SHA/time match, the script treats the release as external.

A. MEASURE releases before any new lever. Execute A.1–A.2 once per wake as a plain `terminal` command (allow up to
   160 seconds for the initial backfill); do not use `execute_code` or reconstruct judgments yourself:

   `python3 -I ~/.local/share/z0live/rubric/judge_releases.py`

   Use the script's exit status, stdout and `~/.local/share/z0live/rubric/release-judgments.jsonl`. If the command fails,
   report a cron failure and stop before B rather than judging just the latest roll or assuming a pass.
   1. The script visits every successful `released`/`deployed` attempt in `deploy.log`, keyed by Studio-local timestamp,
      SHA and occurrence. It compares the previous seven days with calls starting in the release window, ending at the
      next release, a confirmed watcher rollback, or 72 h, whichever is first (up to now if still open). It uses the production
      call rubric with wall bounds, a 3-user-turn minimum for turn metrics, and the release adapter revision for attribution.
   2. Startup axes judge from the first sample. Turn gates and intel's registered primary require two scored calls.
      Missing evidence is unmeasured, including unattributed cache and windows with no provable revision. Open windows
      are re-scored; completed windows retain their numeric results and sample counts. The script prints `NOTICE` only
      for new regressions and retains each notice as `notice_pending`. Local output is not delivery. Do not send from
      this job while delivery is local, repeat an old pending notice, or mark one delivered without an approved route's
      acceptance; pending notices can be recovered from the ledger by that route's owner.
   3. For each new regression, the script's `NOTICE` line gives SHA, metric, before/after and target or noise margin. For external
      releases **never roll back**: the post-roll watcher in `latency_gate.py` owns rollback (see
      [docs/LATENCY-GATE.md](https://github.com/kvnloo/z0live/blob/29621ad/docs/LATENCY-GATE.md)). Only for intel's
      own roll, and only if it is still the same active deploy (verify `route.json`, the active `release-<slot>` link,
      and no intervening deploy/rollback) and no call is open, use the existing rollback via
      `bash <worktree at prev_sha>/deploy/macos/release.sh <prev_sha>`. Record `reverted` only after verifying the route;
      if superseded, record the measured regression with no rollback. Keep intel's `deploys.jsonl` in sync with its own
      outcomes. Use the approved owner notification route and record whether it accepted the notice. Local cron output
      is not delivery. Reports and receipts contain numeric results and release IDs/timestamps, never trace payloads.

B. DEPLOY a lever only if ALL hold: no active intel deploy is still waiting for step A; the PR touches only voice-adapter/ (no deploy/, plugin
   __init__.py, launchd, config) and only speed/context/lane-card/status-line behaviour; full suite green (only the known failure);
   a replay of production traces beats the base beyond its noise band (bench-only wins never deploy); no open call; free disk >= 25 GiB;
   the active release is an ancestor of the PR head. Then: rebase onto newest origin/fix/chat-skip-subagent, re-run the full suite,
   fast-forward push HEAD:fix/chat-skip-subagent, and run `bash <YOUR WORKTREE>/deploy/macos/release.sh <sha>` from your worktree (NOT
   the main checkout, whose script is stale). release.sh runs voice-adapter/.venv/bin/python OF THE WORKTREE: re-create the .venv symlink
   after committing (it stays untracked) or the roll exits 1 silently. Verify: route.json steady, the active slot links to releases/<sha>, and
   the active profile's `plugins/z0live` points to the same release. Log "deployed" with prev_sha = the release active before.
   Comment on the PR that it shipped. Send the owner one line with what shipped, the replay number, and the evidence thresholds for step A.
C. At most one deploy per wake and per 24 h. Never touch atlas-engine-tv, the conductor, or another workstream's release.

## Ranked backlog (from the 11-27 baseline; see S3-REPORT.md for evidence)
1. SHIP-OR-KILL the unshipped KEEPs: C56 lane-brief compress (PR #154), r14 context compressor (PR #179), barge-in arms (PRs #90/#113/#114) sit on
   staging/exp branches; none is in prod (release 200e901 has no brief_compress.py). For each: for each, create a NEW branch exp/intel-<id> from origin/fix/chat-skip-subagent that cherry-picks/wires it, run the suite, open a NEW PR into fix/chat-skip-subagent carrying the rubric hypothesis ("moves deleg_first_answer_p50_s"), or write a PR comment saying why not. NEVER close, force-push or rebase an existing PR or branch. No lever counts until it is on prod. (Wake 1 already did C56: exp/intel-c56.)
2. `cards_stale_pct` / `lane_skip_pct`: late lane cards for a still-open ask can be dropped as stale after a newer request. Keep a card until the request is superseded by a request on the same topic or answered. Speak the best late card once. Verify by replay.
3. Delegated first answer, unanswered requests, and unproven claims: measure after the ledger/job work ships. Add a gate that requires a receipt for each claim.
4. `turns_no_audible_reply_pct`: use replay to distinguish intended silence from missing audio.
5. `ttfw_p90_s`: replay the slowest turns to find which leg causes the delay.
6. Prediction and pre-warm: with a cached brief, try speculative pre-fetch of the likely next topic into the voice
   context while the user talks. Use replay to check whether the prefetched fact appears in the accepted answer. Define a prediction-hit metric first.
7. Instrument: the realtime provider usage event has no cached-token field, so voice-leg prompt-cache hit is unobservable; add a proxy (instructions_sha256 stable + TTFW by turn
   index) before claiming caching wins on the voice leg.
