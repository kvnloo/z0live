"""The voice adapter's opt-out for unsolicited status speech."""
import os


def enabled() -> bool:
    return os.environ.get("Z0LIVE_QUIET", "1") != "0"