#!/usr/bin/env bash
# Build the Rust trace_codec backend and install it as native/z0codec_rs.so (gitignored).
# PYO3_PYTHON picks the interpreter the extension is built for (default: the release venv's python).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
export PYO3_PYTHON="${PYO3_PYTHON:-/Users/kvn/.local/share/z0live/releases/4d9bf75/voice-adapter/.venv/bin/python}"
export PATH="$HOME/.cargo/bin:$PATH"
cd "$here/rust"
cargo build --release
lib=libz0codec_rs.so
if [ "$(uname)" = Darwin ]; then lib=libz0codec_rs.dylib; fi
cp "target/release/$lib" "$here/z0codec_rs.so"
echo "built $here/z0codec_rs.so"
