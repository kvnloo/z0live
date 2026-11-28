"""Parent-side client for a private, disposable Meetings guest worker."""

import asyncio
from contextlib import suppress
import json
from pathlib import Path
import re
import socket
import tempfile
import uuid

from .guest_profile import GUEST_PROFILE_NAME

MAX_TEXT = 4096  # UTF-8 bytes
MAX_FRAME = 32768
LOCAL_PROVIDER = "lmstudio"  # Hermes' explicit short-context local OpenAI-compatible route
_ROUTE = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", re.ASCII)
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", re.ASCII)


class GuestUnavailable(RuntimeError):
    """Safe to show as an unavailable guest lane; never retry on another lane."""


def validate_route(url, model):
    match = _ROUTE.fullmatch(url)
    if (not match or int(match[1]) > 65535 or int(match[1]) in {8644, 8645, 8646, 18644, 18645}
            or not _MODEL.fullmatch(model)):
        raise ValueError("need an explicit local guest inference route and exact model")
    return int(match[1])


def valid_text(text):
    try:
        return isinstance(text, str) and bool(text.strip()) and len(text.encode("utf-8")) <= MAX_TEXT
    except UnicodeError:
        return False


def frame(data):
    raw = json.dumps(data, separators=(",", ":")).encode("ascii") + b"\n"
    if len(raw) > MAX_FRAME:
        raise ValueError("guest frame too large")
    return raw


class GuestHermes:
    """Owns one child. The only application payload accepted is one question at a time."""

    def __init__(self, proc, reader, writer, timeout, run_dir):
        self._proc = proc
        self._reader = reader
        self._writer = writer
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._closed = False
        self._identity = {}
        self.run_dir = run_dir

    @property
    def identity(self):
        return {**self._identity, "tools": list(self._identity["tools"])}

    @classmethod
    async def start(cls, *, python, hermes_source, installed_guest, scratch,
                    provider_url, model, timeout=30.0):
        """All launch arguments belong to the trusted room host, never to participants."""
        try:
            validate_route(provider_url, model)
            if not 0 < timeout <= 60:
                raise ValueError("invalid timeout")
            python = Path(python)
            if not python.is_absolute() or not python.is_file():
                raise ValueError("expected an absolute prebuilt Hermes Python")
            source = Path(hermes_source).resolve(strict=True)
            guest = Path(installed_guest).resolve(strict=True)
            if guest.parts[-2:] != ("profiles", GUEST_PROFILE_NAME):
                raise ValueError("expected the configured Meetings profile")
            scratch = Path(scratch).resolve(strict=True)
            live_root = guest.parents[1]
            if (scratch == live_root or scratch.is_relative_to(live_root / "profiles")
                    or scratch.is_relative_to(source)):
                raise ValueError("scratch must not be inside a profile or Hermes source")
            run = Path(tempfile.mkdtemp(prefix="meeting-guest-", dir=scratch))
            home = run / ".hermes" / "profiles" / GUEST_PROFILE_NAME
            home.mkdir(parents=True, mode=0o700)
            # Never inherit keys, profile selectors, proxy variables, PATH, cwd or stdin.
            env = {"HOME": str(run), "HERMES_HOME": str(home), "TMPDIR": str(run),
                   "PATH": "/usr/bin:/bin", "NO_COLOR": "1", "MEETINGS_GUEST_PROFILE": GUEST_PROFILE_NAME}
            ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            with ours, theirs:
                # Ownership of the duplicated endpoint passes to the asyncio writer.
                reader, writer = await asyncio.open_connection(sock=ours.dup(), limit=MAX_FRAME)
                try:
                    proc = await asyncio.create_subprocess_exec(
                        str(python), "-I", "-B", str(Path(__file__).with_name("guest_host.py").resolve()),
                        str(theirs.fileno()), str(source), str(guest), provider_url, model, str(timeout),
                        cwd=run, env=env, pass_fds=(theirs.fileno(),),
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL)
                except BaseException:
                    writer.close()
                    raise
            client = cls(proc, reader, writer, timeout, run)
            try:
                async with asyncio.timeout(timeout):
                    ready = await client._receive()
                expected = {"pid": proc.pid, "profile": GUEST_PROFILE_NAME, "home": str(home),
                            "route": provider_url, "provider": LOCAL_PROVIDER, "model": model, "tools": []}
                if ready != expected or proc.returncode is not None:
                    raise GuestUnavailable("guest child failed identity check")
                client._identity = ready
                return client
            except BaseException:
                await client.aclose()
                raise
        except (OSError, ValueError, TimeoutError):
            raise GuestUnavailable("guest host could not start") from None

    async def _receive(self):
        try:
            raw = await self._reader.readline()
            if not raw or len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
                raise ValueError("incomplete frame")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("invalid frame")
        except (OSError, ValueError):
            raise GuestUnavailable("guest host disconnected or sent an invalid response") from None
        if set(data) == {"error"} and data["error"] in {"policy", "startup", "inference", "protocol"}:
            raise GuestUnavailable(f"guest host rejected {data['error']}")
        return data

    async def answer(self, text: str) -> str:
        if not valid_text(text):
            raise ValueError("expected a nonempty guest question of at most 4096 UTF-8 bytes")
        if self._lock.locked():
            raise GuestUnavailable("guest host is busy")
        async with self._lock:
            if self._closed or self._proc.returncode is not None:
                raise GuestUnavailable("guest host is closed")
            request = uuid.uuid4().hex
            try:
                async with asyncio.timeout(self._timeout):
                    self._writer.write(frame({"id": request, "text": text}))
                    await self._writer.drain()
                    reply = await self._receive()
                if (self._closed or set(reply) != {"id", "text"} or reply["id"] != request
                        or not valid_text(reply["text"])):
                    raise GuestUnavailable("guest host returned an unexpected answer")
                return reply["text"]
            except BaseException as exc:
                # Do not reuse a channel after uncertain delivery (including cancellation).
                self._closed = True
                self._writer.close()
                if isinstance(exc, (OSError, TimeoutError)):
                    raise GuestUnavailable("guest host answer unavailable") from None
                raise

    async def aclose(self):
        self._closed = True
        self._writer.close()
        with suppress(OSError):
            await self._writer.wait_closed()
        try:
            async with asyncio.timeout(self._timeout + 2):
                await self._proc.wait()
        except TimeoutError:
            raise GuestUnavailable("guest child has not exited") from None
