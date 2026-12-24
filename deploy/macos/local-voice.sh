#!/bin/bash
# The opt-in local voice engine (voice-adapter/local_voice_server.py) on the Studio. Off unless turned on.
#   deploy/macos/local-voice.sh on       set up if needed, start the server job, then `z0live engine local`
#   deploy/macos/local-voice.sh off      `z0live engine gpt-live`, then stop the server job (waits for no open call)
#   deploy/macos/local-voice.sh status   engine setting, server job, /health
#   deploy/macos/local-voice.sh setup    venv from voice-adapter/local_voice.lock + models (idempotent)
# The job runs the active release's code (voice-slots route), so only merged code serves calls. Every call that
# asks for the local engine is still admitted only when the server is up and the host is not loaded; otherwise
# that call runs GPT-Live (trace: engine.admission / engine.unavailable).
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
# Machine-specific settings (e.g. Z0LIVE_LOCAL_VOICE_MODELS_SRC): the gitignored .env.local, see .env.example.
for f in "${XDG_CONFIG_HOME:-$HOME/.config}/z0live/.env.local" "$REPO/.env.local"; do
  if [ -f "$f" ]; then set -a; . "$f"; set +a; fi
done
Z0=$HOME/.local/share/z0live
HOME_DIR=$Z0/local-voice
VENV=$HOME_DIR/venv
MODELS=$HOME_DIR/models
# Where setup copies the models from (smart-turn-v3.2-cpu.onnx and lfm25-audio/).
SRC_MODELS=${Z0LIVE_LOCAL_VOICE_MODELS_SRC:-$Z0/models-src}
PYBASE=${Z0LIVE_LOCAL_VOICE_PYTHON:-/opt/homebrew/opt/python@3.13/bin/python3.13}
SMART_SHA=2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f
LABEL=com.zer0.z0live.local-voice
PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
PORT=${Z0LIVE_LOCAL_VOICE_PORT:-8656}
D="gui/$(id -u)"
LOG=$Z0/deploy.log
say() { echo "$(date '+%F %T') local-voice: $*" | tee -a "$LOG"; }
# The lanes config only validates with the voice slots' env (voice.env read as run.sh does for "voice-slot",
# e.g. Z0LIVE_SR_URL); `engine` refuses to write otherwise.
engine() { (set -a; set -- voice-slot "$@"; [ -f "$HOME/.config/z0live/voice.env" ] && . "$HOME/.config/z0live/voice.env"
            set +a; shift; "${Z0LIVE_PY:-python3}" "$REPO/bin/z0live" engine "$@"); }

setup() {
  mkdir -p "$HOME_DIR" "$MODELS" "$HOME/Library/Logs/z0live/local-voice"
  if [ ! -x "$VENV/bin/python" ] || ! cmp -s "$REPO/voice-adapter/local_voice.lock" "$VENV/local_voice.lock"; then
    "$PYBASE" -m venv "$VENV"
    "$VENV/bin/pip" install -q --disable-pip-version-check -r "$REPO/voice-adapter/local_voice.lock"
    cp "$REPO/voice-adapter/local_voice.lock" "$VENV/local_voice.lock"
  fi
  if [ ! -f "$MODELS/smart-turn-v3.2-cpu.onnx" ]; then cp "$SRC_MODELS/smart-turn-v3.2-cpu.onnx" "$MODELS/"; fi
  [ "$(shasum -a 256 "$MODELS/smart-turn-v3.2-cpu.onnx" | cut -d' ' -f1)" = "$SMART_SHA" ] \
    || { say "FAILED: smart-turn checksum mismatch"; exit 1; }
  if [ ! -d "$MODELS/lfm25-audio/llama-liquid-audio-macos-arm64" ]; then
    mkdir -p "$MODELS/lfm25-audio"
    cp -R "$SRC_MODELS/lfm25-audio/." "$MODELS/lfm25-audio/"
  fi
  [ -f "$Z0/models/gemma4-e4b.gguf" ] || { say "FAILED: $Z0/models/gemma4-e4b.gguf missing"; exit 1; }
}

plist() {  # the job resolves the active release when it starts
  cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string><string>-c</string>
    <string>active=\$(sed -n 's/.*"active": *\([0-9]*\).*/\1/p' "$Z0/voice-slots/route.json"); rel=\$(readlink -f "$Z0/voice-slots/release-\$active"); exec "$VENV/bin/python" -E -s "\$rel/voice-adapter/local_voice_server.py" --port $PORT --smart-turn "$MODELS/smart-turn-v3.2-cpu.onnx" --liquid-dir "$MODELS/lfm25-audio"</string>
  </array>
  <key>ProcessType</key><string>Interactive</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/z0live/local-voice/server.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/z0live/local-voice/server.log</string>
</dict>
</plist>
PLIST
}

health() { curl -sf -m2 "http://127.0.0.1:$PORT/health"; }

case "${1:-status}" in
  setup) setup; say "setup done" ;;
  on)
    setup
    if ! launchctl print "$D/$LABEL" >/dev/null 2>&1; then
      plist
      launchctl bootstrap "$D" "$PLIST"
    fi
    for _ in $(seq 120); do health >/dev/null && break; sleep 2; done
    health >/dev/null || { say "FAILED: server not serving on :$PORT (see ~/Library/Logs/z0live/local-voice/)"; exit 1; }
    engine local >/dev/null
    say "on: next call asks for the local engine (admitted only when the host is not loaded)"
    ;;
  off)
    engine gpt-live >/dev/null
    say "engine set to gpt-live"
    if launchctl print "$D/$LABEL" >/dev/null 2>&1; then
      until "$REPO/deploy/macos/apply-when-idle.sh" --check >/dev/null; do sleep 10; done  # a local call may be open
      launchctl bootout "$D/$LABEL" || true
      say "server stopped"
    fi
    ;;
  status)
    engine
    launchctl print "$D/$LABEL" >/dev/null 2>&1 && echo "job: loaded" || echo "job: not loaded"
    health || echo "server: not serving on :$PORT"
    echo
    ;;
  *) echo "usage: $0 on|off|status|setup" >&2; exit 2 ;;
esac
