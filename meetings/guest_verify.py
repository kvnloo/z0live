"""Browser-independent integration proof. Uses only synthetic questions."""

import argparse
import asyncio
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from meetings.guest_client import GuestHermes, GuestUnavailable

QUESTION = "What is the capital of Japan? Reply with just the city name, no tools."


async def expect_unavailable(call):
    try:
        await call
    except GuestUnavailable:
        return
    raise AssertionError("guest lane accepted a request it should have refused")


async def tool_response_control(opts):
    # It is the real Hermes child throughout. Only this negative control replaces
    # the inference socket with a deterministic OpenAI wire fixture.
    requests = []

    async def provider(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            headers = dict(line.lower().split(b":", 1) for line in head.split(b"\r\n")[1:-2])
            body = json.loads(await reader.readexactly(int(headers[b"content-length"])))
            requests.append((head.split(b"\r\n", 1)[0], body))
            wire = json.dumps({"model": opts["model"], "choices": [{"finish_reason": "tool_calls",
                "message": {"role": "assistant", "tool_calls": [{"id": "test", "type": "function",
                    "function": {"name": "terminal", "arguments": "{}"}}]}}]}).encode("ascii")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                         + f"Content-Length: {len(wire)}\r\n\r\n".encode("ascii") + wire)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(provider, "127.0.0.1", 0) as fixture:
        port = fixture.sockets[0].getsockname()[1]
        client = await GuestHermes.start(**{**opts, "provider_url": f"http://127.0.0.1:{port}/v1", "timeout": 6})
        try:
            await expect_unavailable(client.answer(QUESTION))
            await expect_unavailable(client.answer("Must not be replayed."))
        finally:
            await client.aclose()
    assert len(requests) == 1, len(requests)
    request, body = requests[0]
    assert request == b"POST /v1/chat/completions HTTP/1.1"
    assert not set(body) & {"tools", "tool_choice", "functions", "function_call"}
    assert [m for m in body["messages"] if m["role"] != "system"] == [{"role": "user", "content": QUESTION}]
    print("negative control: one tool-free request, injected tool response rejected, no replay", flush=True)
    print("closed control run:", client.run_dir, flush=True)


async def verify(opts):
    guest_config = opts["installed_guest"] / "config.yaml"
    before = guest_config.stat()
    await expect_unavailable(GuestHermes.start(**{**opts, "provider_url": "http://127.0.0.1:18644/v1"}))
    await expect_unavailable(GuestHermes.start(**{**opts, "installed_guest": opts["installed_guest"].with_name("tek")}))
    client = await GuestHermes.start(**opts)
    try:
        print("attested child:", json.dumps(client.identity, sort_keys=True), flush=True)
        reply = await client.answer(QUESTION)
        assert reply.strip().rstrip(".").casefold() == "tokyo", repr(reply)
        print("real model reply:", reply, flush=True)
    finally:
        await client.aclose()
    await expect_unavailable(client.answer("Must not be replayed."))
    await tool_response_control(opts)
    after = guest_config.stat()
    assert (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
        after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    print("guest config unchanged; legacy/tek routes and closed child refused", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("python", "hermes-source", "installed-guest", "scratch"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--provider-url", required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    asyncio.run(verify(vars(args)))


if __name__ == "__main__":
    main()
