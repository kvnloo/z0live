"""Resolve the host voice credential inside Hermes's installed Python runtime.

Only the access token and its ChatGPT workspace ID leave this process, over a
pipe to the adapter. Hermes owns OAuth storage, locking and refresh.
"""
import base64
import contextlib
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit


def resolve(profile):
    source = os.environ.get("HERMES_AGENT_SOURCE") or str(Path.home() / ".hermes/hermes-agent")
    sys.path.insert(0, source)
    # The runtime resolver can recover from the external CLI's auth.json on some
    # failures. Make that file unavailable in this child, even during refresh.
    os.environ["CODEX_HOME"] = os.devnull
    import hermes_bootstrap  # noqa: F401 - initialize the installed Hermes runtime
    from hermes_cli.profiles import resolve_profile_env

    os.environ["HERMES_HOME"] = resolve_profile_env(profile)
    from hermes_cli.auth import resolve_codex_runtime_credentials

    def subscription(creds):
        route = urlsplit(creds["base_url"])
        if creds["provider"] != "openai-codex" or route.scheme != "https" or route.netloc != "chatgpt.com":
            raise ValueError("not a ChatGPT subscription route")
        token = creds["api_key"]
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "==="))
        account = claims["https://api.openai.com/auth"]["chatgpt_account_id"]
        if not isinstance(account, str) or not account or not account.isascii() or not account.isprintable():
            raise ValueError("missing or invalid ChatGPT workspace ID")
        return token, account, float(claims["exp"])

    creds = resolve_codex_runtime_credentials(refresh_if_expiring=True)
    token, account, expires = subscription(creds)
    # Hermes's pool-only branch refreshes on force_refresh, unlike the singleton
    # branch which already applied its normal expiry check above.
    if creds.get("source") == "credential_pool" and not expires > time.time() + 60:
        token, account, expires = subscription(resolve_codex_runtime_credentials(force_refresh=True))
    if not expires > time.time() + 60:
        raise ValueError("no fresh ChatGPT access token")
    return {"access_token": token, "account_id": account}


if __name__ == "__main__":
    try:
        with contextlib.redirect_stdout(sys.stderr):
            login = resolve(sys.argv[1])
    except Exception:
        # Resolver/HTTP exceptions may contain credential material. The adapter
        # emits a profile-specific reason without forwarding either child stream.
        sys.exit(1)
    print(json.dumps(login))
