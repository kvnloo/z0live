"""One call's Hermes run limits, and the hang-up rule for asks still waiting. Pure; mutation-gated.

The 12:32 call on 11-30 ran 4 Hermes runs at once (1 chat turn + SIDE_MAX 3) with 3 waiting, so asks #20-#24
queued behind 45-240 s runs and #21-#24 were dropped at hang-up. Runs are I/O-bound waits on Hermes, not a local
resource, so a call now runs 12 agents beside its chat turn and 8 may wait. The owner, 12:56: "Just run them in
parallel. Why do you have to queue it."
"""
from __future__ import annotations

SIDE_MAX_DEFAULT = 12
QUEUE_MAX_DEFAULT = 8
HOST_MAX_DEFAULT = 3
HOST_MAX_LIMITS = (1, 12)


def _env_int(env, name: str, default: int) -> int:
    try:
        value = int(str(env.get(name, default)).strip())
    except ValueError:
        return default
    return max(0, value)


def side_max(env) -> int:
    """Background agents one call may run beside its chat turn (Z0LIVE_SIDE_MAX)."""
    return _env_int(env, "Z0LIVE_SIDE_MAX", SIDE_MAX_DEFAULT)


def queue_max(env) -> int:
    """Requests that may wait for a free run; past that one is refused out loud (Z0LIVE_QUEUE_MAX)."""
    return _env_int(env, "Z0LIVE_QUEUE_MAX", QUEUE_MAX_DEFAULT)


def host_max(env) -> int:
    """Hermes runs one call may have going at once on the host path (Z0LIVE_HOST_MAX): an integer clamped to 1..12;
    unset or not an integer means the default 3."""
    try:
        value = int(str(env.get("Z0LIVE_HOST_MAX", HOST_MAX_DEFAULT)).strip())
    except ValueError:
        return HOST_MAX_DEFAULT
    low, high = HOST_MAX_LIMITS
    return min(high, max(low, value))


def handoffs(waiting, requests: dict) -> list[tuple[str, str]]:
    """At hang-up: the asks still waiting in line, in line order, each once, as (did, request) to give to background
    agents. An ask is never dropped because the owner hung up before a run was free."""
    out, seen = [], set()
    for did in waiting:
        text = str(requests.get(did) or "").strip()
        if text and did not in seen:
            seen.add(did)
            out.append((did, text))
    return out
