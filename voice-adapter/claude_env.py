"""Minimal process environment for the adapter's Claude CLI children."""
import os
from pathlib import Path


def child_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME") or str(Path.home()),
        "FAST_LANE_CHILD": "1",
    }
    # The macOS Claude CLI finds its login in the user's keychain by account name;
    # without USER/LOGNAME it reports "Not logged in" (Studio, 11-28 release 744d9b4).
    for name in ("USER", "LOGNAME"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    config_dir = os.environ.get("Z0LIVE_CLAUDE_CONFIG_DIR")
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(config_dir)
    return env
