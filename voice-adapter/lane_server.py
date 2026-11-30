"""Model lanes for the call: plain calls through Hermes's logins or a loopback model server.

Runs under the Hermes runtime (it imports hermes-agent), loopback only. The adapter POSTs
  /v1/ask {"provider", "model", "system", "user", "max_tokens", "timeout"} -> {"text", "first_s", "total_s"}
  /v1/ask-pinned additionally requires "account" and an exact server-side binding.
Measured 11-19 on the Studio, warm: Haiku 5.5 0.73 s first token here vs 3.7 s through the Hermes host's agent
turn (desktop/hermes_host.py), Sonnet 5.5 0.74 s vs 2.6 s, Opus 5.5 1.27 s vs 1.25 s.
"""
import json
import logging
import os
import sys
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import timeout as SocketTimeout
from types import MappingProxyType
from urllib.parse import urlsplit

from pinned_lane import Refusal, pinned_ask

sys.path.insert(0, os.environ.get("Z0LIVE_HERMES_SOURCE", os.path.expanduser("~/.hermes/hermes-agent")))
import hermes_bootstrap  # noqa: E402,F401
from agent.auxiliary_client import call_llm  # noqa: E402

LOG = logging.getLogger("z0live.lanes")
PORT = int(os.environ.get("Z0LIVE_LANE_PORT", "8646"))
WARM = os.environ.get("Z0LIVE_LANE_WARM", "claude-subscription-directsdk-experimental:claude-haiku-5-5")
LOCAL_BASE_URL = os.environ.get("Z0LIVE_LOCAL_BASE_URL", "http://127.0.0.1:8650/v1")



def local_chunks(model, messages, max_tokens, timeout):
    url = urlsplit(LOCAL_BASE_URL)
    if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1", "localhost")
            or url.username is not None or url.query or url.fragment):
        raise ValueError("Z0LIVE_LOCAL_BASE_URL must be a loopback HTTP API base URL")
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": True, "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False}, "cache_prompt": True}
    conn = HTTPConnection(url.hostname, url.port, timeout=timeout)
    try:
        conn.request("POST", url.path.rstrip("/") + "/chat/completions", json.dumps(body),
                     {"Content-Type": "application/json", "Accept": "text/event-stream"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"local model server returned HTTP {response.status}")
            for raw in response:
                if not raw.startswith(b"data:"):
                    continue
                data = raw[5:].strip()
                if data == b"[DONE]":
                    return
                chunk = json.loads(data)
                if chunk.get("error"):
                    raise RuntimeError("local model server reported a stream error")
                choices = chunk.get("choices")
                if choices:
                    yield choices[0]["delta"].get("content") or ""
            raise RuntimeError("local model stream ended before [DONE]")
    finally:
        conn.close()


def ask(provider, model, system, user, max_tokens=300, timeout=60.0):
    t0, first, text = time.monotonic(), None, ""
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
    if provider == "local":
        for piece in local_chunks(model, messages, max_tokens, timeout):
            if piece.strip() and first is None:
                first = time.monotonic() - t0
            text += piece
    else:
        out = call_llm(provider=provider, model=model, messages=messages, max_tokens=max_tokens, stream=True,
                       timeout=timeout)
        if hasattr(out, "choices"):  # the Codex route answers whole even when asked to stream (11-19)
            text, first = out.choices[0].message.content or "", time.monotonic() - t0
        else:
            for chunk in out:
                choices = getattr(chunk, "choices", None)
                piece = (choices[0].delta.content if choices else None) or ""
                if piece and first is None:
                    first = time.monotonic() - t0
                text += piece
    return {"text": " ".join(text.split()), "first_s": round(first or 0, 3), "total_s": round(time.monotonic() - t0, 3)}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/v1/ask-pinned":
            return self.ask_pinned()
        if self.path != "/v1/ask":
            return self.reply(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            if "account" in body:
                return self.reply(400, {"error": "use_pinned_endpoint"})
            out = ask(str(body["provider"]), str(body["model"]), str(body.get("system") or ""), str(body["user"]),
                      int(body.get("max_tokens") or 300), float(body.get("timeout") or 60))
            LOG.info("lane %s first=%.2fs total=%.2fs", body["model"], out["first_s"], out["total_s"])
            self.reply(200, out)
        except Exception as exc:  # noqa: BLE001 - a lane failure is a non-answer, never a crash
            LOG.warning("lane failed: %s: %s", type(exc).__name__, str(exc)[:200])
            self.reply(502, {"error": f"{type(exc).__name__}: {str(exc)[:200]}"})

    def ask_pinned(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 256 * 1024:
                raise ValueError
            body = json.loads(self.rfile.read(size))
        except (ValueError, UnicodeError):
            return self.reply(400, {"error": "invalid_pinned_request"})
        try:
            status, payload = pinned_ask(body, getattr(self.server, "pinned_bindings", {}), time.monotonic)
        except Refusal as exc:
            status, payload = exc.status, {"error": exc.code}
        except (TimeoutError, SocketTimeout):
            status, payload = 504, {"error": "provider_timeout"}
        except Exception as exc:  # A provider exception can contain credentials or prompts.
            LOG.warning("pinned lane failed: %s", type(exc).__name__)
            status, payload = 502, {"error": "pinned_transport_error"}
        self.reply(status, payload)

    def reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # noqa: A002 - quiet; lane_server logs its own lines
        pass


def make_server(port=PORT, *, bindings=None):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.pinned_bindings = MappingProxyType(dict(bindings or {}))
    return server


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for spec in filter(None, WARM.split(",")):  # pay the cold start before the first call
        provider, model = spec.split(":", 1)
        try:
            LOG.info("warm %s %s", model, ask(provider, model, "", "Reply with just: ready", 5, 60))
        except Exception as exc:  # noqa: BLE001
            LOG.warning("warm %s failed: %s", model, type(exc).__name__)
    with make_server() as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
