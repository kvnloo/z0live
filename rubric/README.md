# Studio call rubric

Put the production Hermes profile name on one line in `~/.local/share/z0live/rubric/profile`. Then run the release judge from this checkout:

```sh
python3 -I rubric/judge_releases.py
python3 -I rubric/verify_judgments.py
```

The judge reads `deploy.log` and voice traces under `~/.local/share/z0live/`. It writes `rubric/release-judgments.jsonl` under that same data root. `--root` points both commands at a different data root. It does not change which copy of the scorer runs. The snapshot job appends to `~/.local/share/z0live/rubric/history.jsonl`. Keep generated data, call traces, and backups out of Git.

On an existing installation, run `bash deploy/macos/release.sh --rubric-only --install-links` once. This exports the tracked rubric tree from `origin/main` into a read-only snapshot under `~/.local/share/z0live/rubric-sources/`, switches `src` to it atomically, and links the six entry files through `src/rubric/`. It saves the replaced files under `rubric/pre-durable-source/` and leaves the ledgers, profile, and history in place. The runtime does not depend on the checkout that published it.

The normal Mac release refreshes that source from `origin/main` without relinking the entries. A main-merge deploy event can call `bash deploy/macos/release.sh --rubric-only` to refresh the rubric without touching voice slots, even if no voice release is planned. Do not schedule a timer for refresh. The existing cron cadence, delivery, and profile-local snapshot launcher are unchanged.

Run `python3 -I rubric/test_judge_releases.py` to exercise the judge against synthetic traces through a symlink, without reading Studio data.
## Scoring rules (R22)
- Cover rule: a user turn whose `turn.done` lands while the agent's output audio is playing (an `audio.off` output span contains it) is scored `ttfw` 0.0. The provider finalised the turn late, so the next audio is the tail of a reply that began earlier. A turn.done outside any output span (a turn-split stall) keeps its measured ttfw. `ttfw_p50_raw_s` / `ttfw_p90_raw_s` / `ttfw_s` keep the raw next-audio values.
- Ambient turns: turns the adapter marks `user.ambient` (listen mode banter) are excluded from ttfw, the no-audible-reply count and the per-100-turn denominators, repeat and complaint checks. `ambient_turns` and `turns_no_audible_reply_raw_pct` report them.
- Claim proof set: `delegation.start/.background/.receipt/.done`, `lanes.tier`, `lanes.card_spoken`, from 30 s before the claim's speech start to 90 s after its turn end. `unproven_claims_raw_per_10_claims` keeps the earlier rule.
- Exclusion of probe or synthetic calls from a window is not done here; it needs an owner decision.
