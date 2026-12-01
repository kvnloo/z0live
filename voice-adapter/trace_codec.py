"""The adapter's JSON encoder for its hot path: every trace line and every slim() length check (hill climb t_844bd60f).

Output is byte-identical to json.dumps(obj, ensure_ascii=False, default=str) for every backend:

    dumps(obj) -> str      the JSON text
    line(obj)  -> bytes    dumps(obj) + "\\n", UTF-8 (a lone surrogate raises ValueError, as the text file did)

Backends (Z0LIVE_TRACE_CODEC overrides DEFAULT): "python" (one cached stdlib JSONEncoder: json.dumps with keyword
arguments builds a new encoder on every call), "rust" (native/rust, a PyO3 extension) and "go" (native/go, a cgo
c-shared library over the CPython C API, loaded with ctypes.PyDLL). A native backend that is missing or fails its
load-time self-check falls back to "python" and says so in BACKEND_ERROR; it never breaks a call.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

DEFAULT = "python"
NATIVE = Path(__file__).resolve().parent / "native"
_ENC = json.JSONEncoder(ensure_ascii=False, default=str)
_encode = _ENC.encode


def _py_dumps(obj) -> str:
    return _encode(obj)


def _py_line(obj) -> bytes:
    return (_encode(obj) + "\n").encode("utf-8")


dumps, line = _py_dumps, _py_line
BACKEND = "python"
BACKEND_ERROR = ""

_SELF_CHECK = {"t": 1.5, "wall": 1795869526.755, "ev": "rx", "n": 10 ** 30, "f": [1e-05, 1e16, -0.0, float("inf")],
               "s": "caf\u00e9 \"q\" \\ \n\t\x01 \u0b87", "k": {1: None, True: False, 2.5: ()}, "p": Path("/x")}


def _load(name):
    if name == "rust":
        sys.path.insert(0, str(NATIVE))
        try:
            import z0codec_rs  # type: ignore[import-not-found]
        finally:
            sys.path.remove(str(NATIVE))
        return z0codec_rs.dumps, z0codec_rs.line
    if name == "go":
        import ctypes
        lib = ctypes.PyDLL(str(NATIVE / ("libz0codec_go.dylib" if sys.platform == "darwin" else "libz0codec_go.so")))
        for fn in (lib.z0_dumps, lib.z0_line):
            fn.restype = ctypes.py_object
            fn.argtypes = [ctypes.py_object, ctypes.py_object]
        default = str
        return (lambda obj: lib.z0_dumps(obj, default)), (lambda obj: lib.z0_line(obj, default))
    raise ValueError(f"unknown trace codec {name!r}")


def use(name: str) -> str:
    """Switch backend; returns the backend in use (python when a native one cannot load or disagrees with stdlib)."""
    global dumps, line, BACKEND, BACKEND_ERROR
    dumps, line, BACKEND, BACKEND_ERROR = _py_dumps, _py_line, "python", ""
    if name == "python":
        return BACKEND
    try:
        d, ln = _load(name)
        want = _py_dumps(_SELF_CHECK)
        if d(_SELF_CHECK) != want or ln(_SELF_CHECK) != (want + "\n").encode():
            raise ValueError("self-check output differs from json.dumps")
    except Exception as exc:  # noqa: BLE001 - a broken native build must never break a call
        BACKEND_ERROR = f"{name}: {type(exc).__name__}: {exc}"[:300]
        return BACKEND
    dumps, line, BACKEND = d, ln, name
    return BACKEND


use(os.environ.get("Z0LIVE_TRACE_CODEC", DEFAULT))
