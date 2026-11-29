# Studio call rubric

Put the production Hermes profile name on one line in `~/.local/share/z0live/rubric/profile`. Then run the release judge from this checkout:

```sh
python3 -I rubric/judge_releases.py
python3 -I rubric/verify_judgments.py
```

The judge reads `deploy.log` and voice traces under `~/.local/share/z0live/`. It writes `rubric/release-judgments.jsonl` under that same data root. `--root` points both commands at a different data root. It does not change which copy of the scorer runs. The snapshot job appends to `~/.local/share/z0live/rubric/history.jsonl`. Keep generated data, call traces, and backups out of Git.

The two existing cron jobs use entry points in `~/.local/share/z0live/rubric/`. Point `INTEL-PROGRAM.md`, `judge_releases.py`, `call_rubric.py`, and `snapshot.py` there at their counterparts in a maintained `main` checkout. Use file symlinks, not a directory symlink: the ledgers and lock stay in the local directory. The snapshot job's launcher stays in the owning profile's scripts directory. There is no change to cadence or delivery.

Run `python3 -I rubric/test_judge_releases.py` to exercise the judge against synthetic traces through a symlink, without reading Studio data.