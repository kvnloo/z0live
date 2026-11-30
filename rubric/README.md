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