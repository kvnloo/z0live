"""Exec-only Meetings child using the installed Hermes AIAgent, not a gateway."""

import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from meetings.guest_client import LOCAL_PROVIDER, MAX_FRAME, frame, valid_text, validate_route
from meetings.guest_profile import GUEST_PROFILE_NAME


class PolicyError(RuntimeError):
    pass


def load_guest_policy(guest, home, route, model):
    from ruamel.yaml import YAML

    # Take only the tool/memory/fallback policy from the installed guest config.
    # Do not copy credentials, plugins, hooks, sessions, skills or model config.
    fd = os.open(guest / "config.yaml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise PolicyError()
        raw = f.read(65537)
    if len(raw) > 65536:
        raise PolicyError()
    cfg = YAML(typ="safe").load(raw)
    if (cfg["platform_toolsets"]["api_server"] != [] or cfg["mcp_servers"] != {}
            or cfg["fallback_providers"] != [] or cfg["memory"]["memory_enabled"] is not False
            or cfg["memory"]["user_profile_enabled"] is not False):
        raise PolicyError()
    config = {
        "model": {"provider": LOCAL_PROVIDER, "default": model, "base_url": route,
                  "context_length": 4096, "streaming": False},
        "platform_toolsets": {"api_server": []}, "mcp_servers": {}, "fallback_providers": [],
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "curator": {"enabled": False}, "compression": {"enabled": False},
        "plugins": {"enabled": []}, "hooks": {}, "checkpoints": {"enabled": False},
        "agent": {"max_turns": 1}, "skills": {"disabled": ["*"]},
    }
    with (home / "config.yaml").open("x", encoding="utf-8") as f:
        json.dump(config, f)  # JSON is valid YAML


def fence_network(port):
    # Defense in depth for Python code, not an OS sandbox for native code.
    address = ("127.0.0.1", port)

    def audit(event, args):
        if event == "socket.connect" and args[1] != address:
            raise PolicyError()
        if event == "socket.getaddrinfo" and tuple(args[:2]) != address:
            raise PolicyError()
        if event in {"socket.bind", "socket.sendto", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"}:
            raise PolicyError()

    sys.addaudithook(audit)


def runner(route, model, home):
    import httpx
    from openai import OpenAI
    from gateway.session_finite import finite_turn_scope
    from run_agent import AIAgent

    class OneCompletion(httpx.HTTPTransport):
        """Verify the actual wire call and pin one successful model response per turn."""

        def __init__(self, question):
            super().__init__(retries=0)
            self.question = question
            self.sent = False
            self.completed = False
            self.stage = "before-wire"

        def mark(self, stage):
            self.stage = stage
            (home / "guest-wire-stage").write_text(stage, encoding="ascii")

        def handle_request(self, request):
            if (self.sent or self.question is None or request.method != "POST"
                    or str(request.url) != route + "/chat/completions"):
                raise PolicyError()
            body = json.loads(request.content)
            messages = body["messages"]
            self.mark("model-stream")
            if body.get("model") != model or body.get("stream") not in (False, None):
                raise PolicyError()
            self.mark("tools")
            if any(k in body for k in ("tools", "tool_choice", "functions", "function_call")):
                raise PolicyError()
            self.mark("messages")
            if [m for m in messages if m.get("role") != "system"] != [{"role": "user", "content": self.question}]:
                raise PolicyError()
            self.sent = True
            self.mark("connect")
            request.extensions["timeout"] = {name: 12.0 for name in ("pool", "connect", "write", "read")}
            with_response = super().handle_request(request)
            try:
                if with_response.status_code != 200:
                    raise PolicyError()
                self.mark("read")
                payload = bytearray()
                for chunk in with_response.iter_bytes():
                    payload.extend(chunk)
                    if len(payload) > 65536:
                        raise PolicyError()
                wire = json.loads(payload)
                self.mark("validate-response")
                choices = wire["choices"]
                message = choices[0]["message"]
                if (wire.get("model") != model or len(choices) != 1 or choices[0]["finish_reason"] != "stop"
                        or message.get("role") != "assistant" or message.get("tool_calls")
                        or message.get("function_call") or not valid_text(message.get("content"))):
                    raise PolicyError()
                self.completed = True
                self.mark("complete")
                return httpx.Response(200, content=bytes(payload), headers={"Content-Type": "application/json"})
            finally:
                with_response.close()

    def turn(question=None):
        transport = OneCompletion(question)
        with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=15) as http:
            class TextOnlyAgent(AIAgent):
                def _create_openai_client(self, *_args, **_kwargs):
                    return OpenAI(base_url=route, api_key="no-credential-local", max_retries=0, http_client=http)

                def _execute_tool_calls(self, *_args, **_kwargs):
                    raise PolicyError()

            agent = TextOnlyAgent(
                provider=LOCAL_PROVIDER, base_url=route, api_key="no-credential-local", api_mode="chat_completions",
                model=model, enabled_toolsets=[], fallback_model={}, credential_pool=None, max_tokens=256,
                reasoning_config={"enabled": False}, max_iterations=1, quiet_mode=True, run_budget_seconds=19,
                platform="api_server", cwd=str(home), skip_context_files=True, skip_memory=True,
                skip_background_review=True, load_soul_identity=False, checkpoints_enabled=False,
                ephemeral_system_prompt="You are a meeting guest. Give a brief spoken answer. Output plain text only.")
            try:
                if (getattr(agent, "tools", None) != [] or getattr(agent, "valid_tool_names", None) != set()
                        or getattr(agent, "provider", None) != LOCAL_PROVIDER or getattr(agent, "model", None) != model
                        or agent.base_url != route or agent.api_mode != "chat_completions"):
                    raise PolicyError()
                setattr(agent, "_persist_disabled", True)
                if question is None:  # Verify the instantiated tool surface before accepting text.
                    return None
                try:
                    with finite_turn_scope(True):
                        result = agent.run_conversation(question, conversation_history=[])
                finally:
                    (home / "guest-wire-stage").write_text(transport.stage, encoding="ascii")
                text = result.get("final_response")
                if (not transport.completed or result.get("completed") is not True or result.get("failed")
                        or result.get("partial") or result.get("interrupted") or not valid_text(text)):
                    raise PolicyError()
                return text
            finally:
                agent.close()

    return turn


def serve(channel, source, guest, route, model, deadline):
    os.umask(0o077)
    logging.disable(logging.CRITICAL)  # Native Hermes INFO logs otherwise include prompt previews.
    home = Path(os.environ["HERMES_HOME"])
    phase = "startup"
    try:
        port = validate_route(route, model)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, deadline)
        if (not sys.flags.isolated or guest.parts[-2:] != ("profiles", GUEST_PROFILE_NAME) or home == guest
                or home != Path(os.environ["HOME"]) / ".hermes" / "profiles" / GUEST_PROFILE_NAME):
            raise PolicyError()
        sys.path.insert(0, str(source))
        # The explicitly selected prebuilt interpreter already has dependencies.
        # Do not import CLI bootstrap: it can provision or repair an install.
        from hermes_constants import get_hermes_home
        load_guest_policy(guest, home, route, model)
        if get_hermes_home() != home:
            raise PolicyError()
        fence_network(port)
        turn = runner(route, model, home)
        turn()
        signal.setitimer(signal.ITIMER_REAL, 0)
        channel.sendall(frame({"pid": os.getpid(), "profile": GUEST_PROFILE_NAME, "home": str(home),
                               "route": route, "provider": LOCAL_PROVIDER, "model": model, "tools": []}))
        with channel.makefile("rb") as inp:
            while True:
                phase = "protocol"
                raw = inp.readline(MAX_FRAME + 1)
                if not raw:
                    return 0
                if len(raw) > MAX_FRAME or not raw.endswith(b"\n"):
                    raise ValueError()
                request = json.loads(raw)
                if (not isinstance(request, dict) or set(request) != {"id", "text"}
                        or not isinstance(request["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", request["id"])
                        or not valid_text(request["text"])):
                    raise ValueError()
                phase = "inference"
                signal.setitimer(signal.ITIMER_REAL, deadline)
                answer = turn(request["text"])
                signal.setitimer(signal.ITIMER_REAL, 0)
                channel.sendall(frame({"id": request["id"], "text": answer}))
    except Exception as exc:
        from traceback import extract_tb
        try:
            with (home / "guest-failure.json").open("x", encoding="utf-8") as f:
                json.dump({"phase": phase, "exception": type(exc).__name__,
                           "frames": [[Path(x.filename).name, x.lineno, x.name]
                                      for x in extract_tb(exc.__traceback__)]}, f)
        except OSError:
            pass
        try:
            channel.sendall(frame({"error": "policy" if isinstance(exc, PolicyError) else phase}))
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    fd, source, guest, url, name, deadline = sys.argv[1:]
    with socket.socket(fileno=int(fd)) as private_channel:
        os.set_inheritable(private_channel.fileno(), False)
        sys.exit(serve(private_channel, Path(source), Path(guest), url, name, float(deadline)))
