#!/usr/bin/env bash
# Build native/libz0codec_go.dylib (cgo c-shared; Python symbols resolve from the host process, libpython is not linked).
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${Z0_PYTHON:-/Users/kvn/.local/share/z0live/releases/4d9bf75/voice-adapter/.venv/bin/python}"
inc="${Z0_PY_INCLUDE:-$("$PY" -c 'import sysconfig;print(sysconfig.get_paths()["include"])')}"
export CGO_ENABLED=1 CGO_CFLAGS="-I$inc -O2" CGO_LDFLAGS="-undefined dynamic_lookup"
out="$here/libz0codec_go.dylib"; [ "$(uname)" = Darwin ] || out="$here/libz0codec_go.so"
cd "$here/go"
"${GO:-/opt/homebrew/bin/go}" build -trimpath -buildmode=c-shared -o "$out" .
echo "built $out"
