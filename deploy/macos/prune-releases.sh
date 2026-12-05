#!/bin/bash
# Keep the releases that matter and delete the rest. Called by release.sh after the latency gate passed and the roll finished.
# Usage: prune-releases.sh [--dry-run]   (Z0LIVE_HOME overrides ~/.local/share/z0live)
# Kept: every release a voice slot points at (live + the rollback target), every release a Hermes profile's
# plugins/z0live link points at, and the newest release by mtime (the spare). Everything else under releases/ goes.
set -euo pipefail
DRY=0; [ "${1:-}" = --dry-run ] && DRY=1
Z0=${Z0LIVE_HOME:-$HOME/.local/share/z0live}
REL=$(cd "$Z0/releases" && pwd -P)
# Refuse to prune when no slot release exists: the live release must be identifiable.
if ! ls "$Z0"/voice-slots/release-* >/dev/null 2>&1; then echo "prune-releases: no voice slots; not pruning" >&2; exit 0; fi
KEEP=$(mktemp); trap 'rm -f "$KEEP"' EXIT
keep() { local t; t=$(readlink -f "$1" 2>/dev/null) || return 0; [ "$(dirname "$t")" = "$REL" ] && basename "$t" >> "$KEEP"; return 0; }
for l in "$Z0"/voice-slots/release-*; do keep "$l"; done
for l in "${Z0LIVE_PROFILES:-$HOME/.hermes/profiles}"/*/plugins/z0live; do [ -L "$l" ] && keep "$l"; done
NEWEST=$(ls -t "$REL" | head -1); [ -n "$NEWEST" ] && echo "$NEWEST" >> "$KEEP"
for d in "$REL"/*/; do
  n=$(basename "$d")
  grep -qx "$n" "$KEEP" && continue
  if [ $DRY = 1 ]; then echo "would delete $n"; continue; fi
  chmod -R -P u+w "$d" && rm -rf -- "${d%/}"
  echo "$(date '+%F %T') pruned release $n" | tee -a "$Z0/deploy.log"
done
git -C "${Z0LIVE_REPO:-$HOME/workspace/sandbox/repos/z0live}" worktree prune 2>/dev/null || true
