#!/bin/bash
# Deploy a commit to the voice adapter without dropping open calls.
# Usage: deploy/macos/release.sh [commit]   (default: HEAD of this checkout)
# Builds a read-only archive + venv in ~/.local/share/z0live/releases/<sha> (no Git worktree), runs the latency gate
# against the live release, then hands it to the release's own rolling-restart.sh. Safe during a call: an open call
# stays on its old slot until it ends, and its tier lanes switch to this release at their next request
# (`lanes.release_changed` in that call's trace).
#
# Latency gate (voice-adapter/latency_gate.py, the same gate as CI): call start, lane answers, and adapter
# turn-to-audio are benched against the live release on
# this host, with a stub login and with the real Hermes login helper. Slower beyond the noise margin -> refused, unless
# a commit in live..candidate carries `latency-regression-ok: <reason>`. rolling_restart.py refuses a release without
# a passing receipt. After the roll, a watcher reads the first real call on the new release and rolls back to the
# previous release (still pinned on the spare slot) if signaling or unmute is slower than the old release's calls.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
Z0=$HOME/.local/share/z0live
if [ "${1:-}" = --rubric-only ]; then
  shift
  exec python3 -I "$REPO/deploy/macos/refresh-rubric.py" "$REPO" "$@"
fi
if [ -f "$Z0/rubric/profile" ]; then
  python3 -I "$REPO/deploy/macos/refresh-rubric.py" "$REPO"
fi
SHA=$(git -C "$REPO" rev-parse --short "${1:-HEAD}")
# Only pushed code runs (home ADR 3, amended 12-04): services run the bleeding-edge origin/live and main stays the
# reviewed branch. The candidate's tree must equal the tree of a first-parent commit on origin/live or origin/main, so
# a PR-branch merge with main's tree (4a1a7bb) passes and a branch nobody pushed to live or main (b931c94, 11-30) does not.
git -C "$REPO" fetch -q origin live main 2>/dev/null || true
TREE=$(git -C "$REPO" rev-parse "$SHA^{tree}")
DEPLOY_REFS=()
for REF in origin/live origin/main; do
  if git -C "$REPO" rev-parse -q --verify "$REF" >/dev/null; then DEPLOY_REFS+=("$REF"); fi
done
DEPLOY_TREES=$(git -C "$REPO" log --first-parent --format=%T "${DEPLOY_REFS[@]}")
if ! grep -qx "$TREE" <<<"$DEPLOY_TREES"; then
  echo "release.sh: $SHA is not a live or main commit (its tree is on no first-parent origin/live or origin/main commit); push it to live first" >&2
  exit 1
fi
DIR=$Z0/releases/$SHA
RECEIPTS=$Z0/latency/receipts/$SHA
if [ ! -e "$DIR" ] && [ ! -L "$DIR" ]; then
  (
    mkdir -p "$Z0/releases" "$RECEIPTS"
    # Reserve the final path: pip entry points embed the venv's absolute path.
    mkdir "$DIR"
    trap 'chmod -R -P u+w "$DIR"; rm -rf -- "$DIR"' EXIT
    trap 'exit 1' HUP INT TERM
    git -C "$REPO" archive "$SHA" | tar -x -C "$DIR"
    PY=$(readlink -f "${Z0LIVE_RELEASE_PYTHON:-$REPO/voice-adapter/.venv/bin/python3}")
    # The interpreter must not be an out-of-export symlink either.
    "$PY" -m venv --copies "$DIR/voice-adapter/.venv"
    "$DIR/voice-adapter/.venv/bin/pip" install -q --disable-pip-version-check -r "$DIR/voice-adapter/requirements.lock"
    chmod -R -P a-w "$DIR"
    trap - EXIT
  )
fi
if [ -L "$DIR" ] || [ -w "$DIR" ] || [ -e "$DIR/.git" ] || [ -L "$DIR/.git" ] ||
   [ ! -x "$DIR/voice-adapter/.venv/bin/python" ]; then
  echo "release.sh: $DIR is not a prepared read-only export; leaving it untouched" >&2
  exit 1
fi

if [ ! -d "$RECEIPTS" ]; then
  mkdir -p "$RECEIPTS"
fi

# --- latency gate: candidate vs the live release ---
ACTIVE=$(sed -n 's/.*"active": *\([0-9]*\).*/\1/p' "$Z0/voice-slots/route.json")
LIVE=$(readlink -f "$Z0/voice-slots/release-$ACTIVE")
LIVE_SHA=$(basename "$LIVE")
if [ "$LIVE" != "$(readlink -f "$DIR")" ]; then
  # The live release's gate judges the candidate (a candidate cannot loosen its own gate); before the first gated
  # release is live, the candidate's gate is the only one there is.
  GATE=$LIVE/voice-adapter/latency_gate.py
  HEAD_GATE=$DIR/voice-adapter/latency_gate.py
  [ -f "$GATE" ] || GATE=$HEAD_GATE
  [ -f "$GATE" ] || { echo "release.sh: no latency_gate.py in $LIVE_SHA or $SHA; refusing" >&2; exit 1; }
  GATE_PY=$DIR/voice-adapter/.venv/bin/python
  run_gate() {
    local login=$1
    shift
    local args=(--base-dir "$LIVE" --candidate-dir "$DIR" --login "$login" --repo "$REPO"
                --base-rev "$LIVE_SHA" --candidate-rev "$SHA" --store "$Z0/latency")
    local judge=$GATE
    if ! "$GATE_PY" -B "$judge" gate --help | grep -- '--axes' >/dev/null; then
      "$GATE_PY" -B "$judge" gate "${args[@]}" || return
      judge=$HEAD_GATE
    elif ! "$GATE_PY" -B "$judge" --help | grep -F speech_end_to_audio_p95_s >/dev/null; then
      "$GATE_PY" -B "$judge" gate "${args[@]}" --axes callstart,lanes,ttfw || return
      judge=$HEAD_GATE
    fi
    "$GATE_PY" -B "$judge" gate "${args[@]}" --axes callstart,lanes,ttfw "$@"
  }
  for LOGIN in stub real; do
    rm -f "$RECEIPTS/.latency-gate-$LOGIN.json"
    if ! run_gate "$LOGIN" --receipt "$RECEIPTS/.latency-gate-$LOGIN.json"; then
      echo "$(date '+%F %T') REFUSED $SHA: latency gate ($LOGIN login) vs live $LIVE_SHA" | tee -a "$Z0/deploy.log" >&2
      exit 1
    fi
  done
fi

# The release's own roller: an older checkout's copy can carry stale checks (11-29: "Active slot N is not ready").
ROLLER=$DIR/deploy/macos/rolling-restart.sh
[ -x "$ROLLER" ] || ROLLER=$REPO/deploy/macos/rolling-restart.sh
"$ROLLER" "$DIR"
# A successful restart may only have finished draining an earlier release.
"$DIR/voice-adapter/.venv/bin/python" -B - "$REPO/voice-adapter" "$DIR" <<'PYTHON'
import fcntl
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from voice_slots import Slots

release = Path(sys.argv[2])
release_target = release.resolve(strict=True)
releases = release.parent.resolve()
home = Path.home()
slots = Slots(release.parent.parent / "voice-slots")

with (slots.directory / "deploy.lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    if slots.release(slots.read().active).resolve(strict=True) != release_target:
        sys.exit(f"{release} is not active; rerun the release after the previous slot drains")

    for link in sorted((home / ".hermes/profiles").glob("*/plugins/z0live")):
        if not link.is_symlink():
            continue
        old = link.readlink()
        try:
            target = (link.parent / old).resolve()
        except (OSError, RuntimeError):
            continue
        if releases not in target.parents or target == release_target:
            continue
        with tempfile.TemporaryDirectory(prefix=".z0live-link-", dir=link.parent) as temp:
            temporary_link = Path(temp) / "z0live"
            subprocess.run(["ln", "-sfn", release, temporary_link], check=True)
            # macOS mv -h replaces a symlink to a directory without following it.
            subprocess.run(["/bin/mv", "-fh", temporary_link, link], check=True)
        print(f"Repointed {link}: {old} -> {release}")
PYTHON
echo "$(date '+%F %T') released $SHA via rolling restart (latency gate passed vs $LIVE_SHA)" | tee -a "$Z0/deploy.log"

# Stateless jobs that run from the active release (`run.sh live`) pick it up on a restart. The voice falls back to the
# tier lanes while the swarm is down, so no call waits on it. A job that is not installed is skipped; a failed restart
# is reported, never a reason to undo the voice release above.
RELEASE_REAL=$(readlink -f "$DIR")
for label in com.zer0.z0live.swarm; do
  target="gui/$(id -u)/$label"
  launchctl print "$target" >/dev/null 2>&1 || continue
  old=$(launchctl print "$target" 2>/dev/null | sed -n 's/^[[:space:]]*pid = \([0-9]*\)$/\1/p' || true)
  launchctl kickstart -k "$target" || { echo "release.sh: could not restart $label" >&2; continue; }
  pid= cwd=
  for _ in $(seq 60); do
    pid=$(launchctl print "$target" 2>/dev/null | sed -n 's/^[[:space:]]*pid = \([0-9]*\)$/\1/p' || true)
    cwd=$( [ -n "$pid" ] && lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' || true)
    case "$cwd" in "$RELEASE_REAL"/*) [ "$pid" != "$old" ] && break ;; esac
    sleep 0.5
  done
  echo "$(date '+%F %T') restarted $label on $SHA: pid ${old:-none} -> ${pid:-none}, cwd ${cwd:-unknown}" |
    tee -a "$Z0/deploy.log"
done

# --- post-roll: the first real call on this release decides keep or roll back (one-shot, exits after it) ---
if [ "$LIVE" != "$(readlink -f "$DIR")" ]; then
  mkdir -p "$HOME/Library/Logs/z0live"
  nohup "$DIR/voice-adapter/.venv/bin/python" -B "$DIR/voice-adapter/latency_gate.py" watch --release "$DIR" \
    --previous "$LIVE" --since "$(date +%s)" --hours 72 --log "$Z0/latency/watch.jsonl" \
    >> "$HOME/Library/Logs/z0live/latency-watch.log" 2>&1 < /dev/null &
  echo "post-roll latency watch pid $! (log $Z0/latency/watch.jsonl)"
fi
