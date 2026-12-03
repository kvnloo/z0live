#!/bin/bash
# Usage: rolling-restart.sh [prepared-release-directory]
# Omit the release directory to finish a cutover that is still draining.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
Z0="$HOME/.local/share/z0live"
# The roller reads latency/receipts next to voice-slots, not from the release export.
exec "$REPO/voice-adapter/.venv/bin/python" "$REPO/voice-adapter/rolling_restart.py" \
  roll "$Z0/voice-slots" "$@"
