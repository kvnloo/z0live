#!/bin/bash
# launchd entry point: load optional secrets, then exec one voice-adapter script with the repo venv.
set -euo pipefail
# `run.sh live <script>`: run <script> from the active voice release through that release's own run.sh, so its code,
# venv and cwd are releases/<sha>/voice-adapter (home ADR 3, amended 12-04: services run origin/live). release.sh
# restarts these jobs after each roll (com.zer0.z0live.swarm).
if [ "${1:-}" = live ]; then
  SLOTS="$HOME/.local/share/z0live/voice-slots"
  ACTIVE=$(sed -n 's/.*"active": *\([0-9]*\).*/\1/p' "$SLOTS/route.json")
  RELEASE=$(cd "$SLOTS/release-$ACTIVE" && pwd -P)
  shift
  exec "$RELEASE/deploy/macos/run.sh" "$@"
fi
cd "$(dirname "$0")/../../voice-adapter"
# Machine-specific settings (paths, hosts, ports; never secrets): the gitignored .env.local, see .env.example.
# ~/.config/z0live/.env.local first, then the checkout's own, so a staged release still gets them.
for f in "${XDG_CONFIG_HOME:-$HOME/.config}/z0live/.env.local" ../.env.local; do
  if [ -f "$f" ]; then set -a; . "$f"; set +a; fi
done
if [ -f "$HOME/.config/z0live/voice.env" ]; then
  set -a; . "$HOME/.config/z0live/voice.env"; set +a
fi
if [ "${1:-}" = voice-slot ]; then
  exec .venv/bin/python rolling_restart.py run "$HOME/.local/share/z0live/voice-slots" "$2"
fi
# Z0LIVE_PY (set per plist) picks the interpreter: the Hermes runtime for lane_server.py, else the repo venv.
exec "${Z0LIVE_PY:-.venv/bin/python}" "$@"  # paths are relative to voice-adapter/
