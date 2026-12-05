"""Always-on burst swarm: a Haiku lead splits one voice ask into claims, warm read-only workers check one each.

Owner, 12-04 call: "we need to have an always on burst swarm and then Haiku should be able to orchestrate that burst
swarm to rapidly get claims". The tier lanes have no tools, so they SKIP every ask about live state (call 12-04 20:03:
27 SKIPs out of 36 tier races). The conductor's tool lanes start a cold `hermes chat` with a long brief, and their
cards land 30 to 120 s later, after Hermes has already answered.

Here every worker is a `claude -p` Haiku process spawned ahead of time, with read-only tools only. Each one takes one
claim, answers once and is replaced, so no claim sees another's context. Measured 12-04 on the Studio: one claim with
one tool call came back in 2.9 s warm and 3.4 s cold.

A claim is verified only when the worker's FINDING comes with an EVIDENCE excerpt that appears verbatim in the output
of one of its own successful tool calls. The adapter speaks only verified claims.

Loopback only. POST /v1/swarm {"request", "context"?, "deadline"?} streams NDJSON events:
  {"ev": "plan", "claims": [{"q", "where"}], "lead_s", "s"}
  {"ev": "claim", "i", "q", "verified", "finding", "evidence", "tools", "worker_s", "warm", "s"}
  {"ev": "done", "verified", "s"}
GET /health -> {"ok", "warm", "size"}. Every run is appended to $Z0LIVE_DATA_ROOT/swarm/runs.jsonl.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOG = logging.getLogger("z0live.swarm")
PORT = int(os.environ.get("Z0LIVE_SWARM_PORT", "8648"))
URL = os.environ.get("Z0LIVE_SWARM_URL", f"http://127.0.0.1:{PORT}")
SIZE = int(os.environ.get("Z0LIVE_SWARM_WORKERS", "6"))
MAX_CLAIMS = int(os.environ.get("Z0LIVE_SWARM_CLAIMS", "4"))
CLAUDE = os.environ.get("Z0LIVE_SWARM_CLAUDE", "claude")
MODEL = os.environ.get("Z0LIVE_SWARM_MODEL", "haiku")
# Claude seats as config dirs, used round-robin (claude = ~/.claude-sub2, claude3 = ~/.claude: the conductor's
# ADVISOR_SEATS; claude2 is at its weekly cap).
SEATS = [os.path.expanduser(s) for s in os.environ.get("Z0LIVE_SWARM_SEATS", "~/.claude-sub2 ~/.claude").split()]
LEAD_URL = os.environ.get("Z0LIVE_LANE_URL", "http://127.0.0.1:8646/v1/ask")
LEAD = {"provider": "claude-subscription-directsdk-experimental", "model": "claude-haiku-5-5"}
RUNS = Path(os.environ.get("Z0LIVE_DATA_ROOT", str(Path.home() / ".local/share/z0live"))) / "swarm" / "runs.jsonl"
MAX_AGE = 1200  # s; a warm worker older than this is replaced before use
DEADLINE = 20.0
# Read-only: lookups only. sqlite3 only with -readonly; no gh api (it can POST), no git with -C (it reaches push).
TOOLS = ("Read Glob Grep Bash(ls:*) Bash(cd:*) Bash(git log:*) Bash(git show:*) Bash(git status:*) "
         "Bash(git branch:*) Bash(git rev-parse:*) Bash(gh pr view:*) Bash(gh pr list:*) Bash(gh pr checks:*) "
         "Bash(gh issue view:*) Bash(gh run list:*) Bash(gh run view:*) Bash(sqlite3 -readonly:*) "
         "Bash(launchctl list:*) Bash(ps:*) Bash(df:*) Bash(hermes kanban show:*) Bash(hermes kanban list:*)")
WORKER = ("You check one claim for the owner's live voice call on his Mac Studio. Work read-only: look things up, never "
          "change, start or send anything. Use at most 4 tool calls, then answer. Do not read chat transcripts of "
          "other people.\n\nClaim to check: {q}\nWhere to look: {where}\nThe owner asked (context only): {request}\n"
          "{recent}\nReply in exactly this form and nothing else:\nFINDING: <one short spoken sentence with the "
          "verified fact, no ids or paths>\nEVIDENCE: <8 to 200 characters copied exactly from one tool output>\n"
          "If you could not verify it, reply exactly: UNKNOWN: <what you could not check>")
SOURCES = """- running voice release: ~/.local/share/z0live/voice-slots/route.json names the active port; the symlink
  ~/.local/share/z0live/voice-slots/release-<port> points at releases/<sha>
- deploys and rollbacks: ~/Library/Logs/z0live/voice-promote.jsonl, ~/.local/share/z0live/deploy.log
- kanban cards: `hermes kanban show <id>` or `hermes kanban list`
- code and PRs: ~/workspace/repos/<repo> (`git log`), `gh pr view|list -R kvnloo/<repo>`, `gh run list -R kvnloo/<repo>`
- services: `launchctl list | grep <name>`, `ps -ax`; logs in ~/Library/Logs/z0live/
- Hermes chats and sessions: `sqlite3 -readonly ~/.hermes/profiles/<profile>/state.db`
- TV: `curl` is not available; read ~/.local/share/z0live/tv-runtime and the conductor log instead"""
LEAD_SYSTEM = ("You lead a swarm of read-only workers for the owner's live voice call on his Mac Studio. Each worker "
               "can read files, git and gh, `hermes kanban show/list`, launchctl, ps, df and `sqlite3 -readonly` on "
               "~/.hermes/profiles/*/state.db. Split the request into at most {n} independent factual claims, one "
               "lookup each, most important first. A claim is a question plus where to look (paths, repo, command). "
               "Return only JSON: {{\"claims\": [{{\"q\": \"...\", \"where\": \"...\"}}]}}. Return {{\"claims\": []}} "
               "when the request needs no lookup (general knowledge, chit-chat) or asks for an action.\n"
               "Where things are (give the exact path or command):\n" + SOURCES)
LINE_NO = re.compile(r"^\s*\d+[\t→]", re.M)


def flat(text: str) -> str:
    return " ".join(LINE_NO.sub("", text).split())


def verdict(text: str, outputs: list[str]) -> dict:
    """{"finding", "evidence", "verified"} for a worker's final text and its successful tool outputs."""
    finding = re.search(r"^\s*FINDING:\s*(.+?)\s*$", text, re.M)
    evidence = re.search(r"^\s*EVIDENCE:\s*(.+?)\s*$", text, re.M)
    out = {"finding": finding[1] if finding else "", "evidence": evidence[1].strip("`\"' ") if evidence else ""}
    seen = flat(" \n".join(outputs))
    out["verified"] = bool(out["finding"] and len(out["evidence"]) >= 8 and flat(out["evidence"]) in seen)
    return out


def tool_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return ""


class Worker:
    """One pre-spawned `claude -p` session waiting on stdin for its single claim."""

    def __init__(self, seat: str):
        self.seat, self.born, self.lines = seat, time.monotonic(), queue.Queue()
        env = dict(os.environ, CLAUDE_CONFIG_DIR=seat)
        self.proc = subprocess.Popen(
            [CLAUDE, "-p", "--model", MODEL, "--input-format", "stream-json", "--output-format", "stream-json",
             "--verbose", "--allowedTools", TOOLS, "--disallowedTools", "Write Edit NotebookEdit WebFetch WebSearch",
             "--permission-mode", "dontAsk", "--max-turns", "6", "--add-dir", str(Path.home())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env,
            cwd=str(Path.home()), start_new_session=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def fresh(self) -> bool:
        return self.proc.poll() is None and time.monotonic() - self.born < MAX_AGE

    def run(self, prompt: str, until: float) -> dict:
        tools, outputs, names, text = [], [], {}, ""
        try:
            self.proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
            self.proc.stdin.flush()
            while (left := until - time.monotonic()) > 0:
                try:
                    line = self.lines.get(timeout=left)
                except queue.Empty:
                    break
                if line is None:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                body = msg.get("message")
                for part in (body.get("content") if isinstance(body, dict) else None) or []:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "tool_use":
                        names[part.get("id")] = part.get("name")
                        tools.append(f"{part.get('name')} {json.dumps(part.get('input'))[:160]}")
                    elif part.get("type") == "tool_result" and not part.get("is_error"):
                        outputs.append(tool_text(part.get("content")))
                if msg.get("type") == "result":
                    text = str(msg.get("result") or "")
                    break
        except (OSError, ValueError) as exc:
            LOG.warning("worker failed: %s", type(exc).__name__)
        finally:
            self.close()
        return {**verdict(text, outputs), "tools": tools, "text": text[:600]}

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()


class Pool:
    """SIZE warm workers, refilled in the background as claims use them."""

    def __init__(self, size: int = SIZE, spawn=Worker):
        self.size, self.spawn, self.warm, self.lock, self.turn = size, spawn, [], threading.Lock(), 0
        self.wake = threading.Event()

    def seat(self) -> str:
        with self.lock:
            self.turn += 1
            return SEATS[self.turn % len(SEATS)]

    def take(self) -> tuple[Worker, bool]:
        with self.lock:
            while self.warm:
                w = self.warm.pop(0)
                if w.fresh():
                    self.wake.set()
                    return w, True
                w.close()
        self.wake.set()
        return self.spawn(self.seat()), False

    def count(self) -> int:
        with self.lock:
            return sum(w.fresh() for w in self.warm)

    def fill(self):
        while True:
            with self.lock:
                stale = [w for w in self.warm if not w.fresh()]
                self.warm = [w for w in self.warm if w.fresh()]
                need = self.size - len(self.warm)
            for w in stale:
                w.close()
            for _ in range(max(need, 0)):
                w = self.spawn(self.seat())
                with self.lock:
                    self.warm.append(w)
                time.sleep(0.5)  # stagger logins
            self.wake.wait(30)
            self.wake.clear()


def plan(request: str, context: str, n: int = MAX_CLAIMS, timeout: float = 6.0) -> list[dict]:
    """The Haiku lead's claims for one ask, through lane_server's warm Haiku. [] means no lookup is needed."""
    user = (f"Recent call context:\n{context[-1500:]}\n\n" if context else "") + f"Request: {request}"
    body = json.dumps({**LEAD, "system": LEAD_SYSTEM.format(n=n), "user": user, "max_tokens": 400,
                       "timeout": timeout}).encode()
    req = urllib.request.Request(LEAD_URL, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout + 2) as resp:
        text = json.loads(resp.read()).get("text") or ""
    found = re.search(r"\{.*\}", text, re.S)
    claims = json.loads(found[0]).get("claims", []) if found else []
    return [{"q": str(c.get("q", ""))[:300], "where": str(c.get("where", ""))[:300]}
            for c in claims if isinstance(c, dict) and c.get("q")][:n]


def burst(pool: Pool, request: str, context: str = "", deadline: float = DEADLINE, lead=plan):
    """Yield the plan event, then one event per claim as workers finish, then done."""
    t0 = time.monotonic()
    until = t0 + deadline
    try:
        claims = lead(request, context)
        lead_err = None
    except Exception as exc:  # noqa: BLE001 - a failed lead still checks the ask itself
        claims, lead_err = [{"q": request, "where": "wherever the request points"}], type(exc).__name__
    yield {"ev": "plan", "claims": claims, "lead_s": round(time.monotonic() - t0, 3), "lead_error": lead_err,
           "s": round(time.monotonic() - t0, 3)}
    results: queue.Queue = queue.Queue()
    recent = f"Recent call turns:\n{context[-800:]}\n" if context else ""

    def check(i, claim):
        began = time.monotonic()
        warm = False
        try:
            worker, warm = pool.take()
            out = worker.run(WORKER.format(q=claim["q"], where=claim["where"], request=request, recent=recent), until)
        except Exception as exc:  # noqa: BLE001 - one failed worker is one unverified claim, never a stuck burst
            out = {"finding": "", "evidence": "", "verified": False, "tools": [], "text": type(exc).__name__}
        results.put({"ev": "claim", "i": i, "q": claim["q"], **out, "warm": warm,
                     "worker_s": round(time.monotonic() - began, 3)})

    for i, claim in enumerate(claims):
        threading.Thread(target=check, args=(i, claim), daemon=True).start()
    verified = 0
    for _ in claims:
        try:
            ev = results.get(timeout=max(until - time.monotonic(), 0) + 1)
        except queue.Empty:
            break
        verified += ev["verified"]
        yield {**ev, "s": round(time.monotonic() - t0, 3)}
    yield {"ev": "done", "verified": verified, "s": round(time.monotonic() - t0, 3)}


POOL: Pool | None = None


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            return self.send_error(404)
        self.reply({"ok": True, "warm": POOL.count(), "size": POOL.size})

    def do_POST(self):
        if self.path != "/v1/swarm":
            return self.send_error(404)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            request = str(body["request"])
        except (ValueError, KeyError):
            return self.reply({"error": "bad request"}, 400)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        events = []
        for ev in burst(POOL, request, str(body.get("context") or ""), float(body.get("deadline") or DEADLINE)):
            events.append(ev)
            try:
                self.wfile.write((json.dumps(ev) + "\n").encode())
                self.wfile.flush()
            except OSError:
                break  # the call moved on; the run still goes in the log
        record(request, events)

    def reply(self, payload, status=200):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # noqa: A002
        pass


def record(request: str, events: list[dict]):
    try:
        RUNS.parent.mkdir(parents=True, exist_ok=True)
        with RUNS.open("a") as f:
            f.write(json.dumps({"wall": time.time(), "request": request[:500], "events": events}) + "\n")
    except OSError as exc:
        LOG.warning("run log failed: %s", type(exc).__name__)


async def stream(http, request: str, context: str = "", deadline: float = DEADLINE):
    """Adapter side: the swarm's events for one ask, as they arrive."""
    from aiohttp import ClientTimeout
    async with http.post(URL + "/v1/swarm", json={"request": request, "context": context, "deadline": deadline},
                         timeout=ClientTimeout(total=deadline + 12)) as resp:
        if resp.status != 200:
            raise RuntimeError(f"swarm HTTP {resp.status}")
        async for line in resp.content:
            if line.strip():
                yield json.loads(line)


_UP = [0.0, False]


async def up(http) -> bool:
    """Whether the swarm has warm workers, cached for 10 s so a request never waits on it."""
    from aiohttp import ClientTimeout
    if time.monotonic() - _UP[0] < 10:
        return _UP[1]
    try:
        async with http.get(URL + "/health", timeout=ClientTimeout(total=0.4)) as resp:
            ok = resp.status == 200 and (await resp.json()).get("warm", 0) > 0
    except Exception:  # noqa: BLE001 - down is an answer
        ok = False
    _UP[:] = [time.monotonic(), ok]
    return ok


def main():
    global POOL
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    POOL = Pool()
    threading.Thread(target=POOL.fill, daemon=True).start()
    LOG.info("swarm on 127.0.0.1:%d, %d warm %s workers, seats %s", PORT, SIZE, MODEL, len(SEATS))
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
