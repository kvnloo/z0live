#!/usr/bin/env bash
# Replay one call fixture through two revisions of the voice adapter, twice each, and diff when every answer was sent.
#
#   voice-adapter/replay_diff.sh REV_A REV_B FIXTURE.jsonl
#
# Both revisions run under THIS checkout's replay.py (the harness), so a difference is the adapter's, not the
# harness's. The TV is faked (tv_link.press answers 200, nothing is pressed) and the clock is the recorded one.
# Exit 0: each revision gives the same times on both runs (deterministic) and the two revisions agree.
# Exit 1: they differ (the diff is printed). Exit 2: a revision is not deterministic.
# z0live#219: 7bd2725 vs 4a1a7bb on call1232 differed by 100-440 s only because the old harness let the clock run
# during PROOF checks; with this harness they agree except the TV ask #218 answers without Hermes.
set -euo pipefail
[ $# -eq 3 ] || { sed -n '2,12p' "$0"; exit 64; }
A=$1 B=$2 FIXTURE=$(cd "$(dirname "$3")" && pwd)/$(basename "$3")
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(git -C "$HERE" rev-parse --show-toplevel)
PY=${PY:-$HERE/.venv/bin/python}
[ -x "$PY" ] || PY=$(command -v python3)
WORK=$(mktemp -d "${TMPDIR:-/tmp}/replay-diff.XXXXXX")
cleanup() {
  for rev in "$A" "$B"; do git -C "$REPO" worktree remove --force "$WORK/$rev" 2>/dev/null || true; done
  rm -rf "$WORK"
}
trap cleanup EXIT

TV='import sys, tv_link; tv_link.press = lambda act, timeout=0.8: {"ok": True, "seq": 1, "ms": 0.5}'
for rev in "$A" "$B"; do
  git -C "$REPO" worktree add -q --detach "$WORK/$rev" "$rev"
  cp "$HERE/replay.py" "$WORK/$rev/voice-adapter/replay.py"
  for n in 1 2; do
    (cd "$WORK/$rev/voice-adapter" && env -u Z0LIVE_TOPIC_DEPTH HERMES_VOICE_ENGINE=gpt-live "$PY" -c "
try:
    $TV
except ImportError:
    pass  # a revision before tv_link
import replay, sys
sys.exit(replay.main(['timing', '$FIXTURE']))" 2>"$WORK/$rev.err" >"$WORK/$rev.$n.txt") \
      || { tail -20 "$WORK/$rev.err"; echo "replay failed on $rev"; exit 3; }
  done
  if ! cmp -s "$WORK/$rev.1.txt" "$WORK/$rev.2.txt"; then
    echo "$rev is not deterministic:"; diff "$WORK/$rev.1.txt" "$WORK/$rev.2.txt" || true; exit 2
  fi
done
echo "$A and $B are each deterministic ($(wc -l <"$WORK/$A.1.txt" | tr -d ' ') requests)"
if diff "$WORK/$A.1.txt" "$WORK/$B.1.txt"; then echo "same answer times"; else exit 1; fi
