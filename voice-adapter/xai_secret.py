"""Mint a short-lived Grok Voice secret using the service's xAI API key."""
import http.client
import json
import os


class MintError(RuntimeError):
    def __init__(self, status: int | None = None):
        self.status = status
        super().__init__("xAI API key missing" if status is None else f"xAI client_secrets HTTP {status}")


def mint_secret() -> str:
    key = os.environ.get("XAI_API_KEY", "").strip()
    if not key:
        raise MintError()
    conn = http.client.HTTPSConnection("api.x.ai", timeout=15)
    try:
        conn.request("POST", "/v1/realtime/client_secrets",
                     json.dumps({"expires_after": {"seconds": int(os.environ.get("XAI_SECRET_SECONDS", "600"))}}),
                     {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise MintError(response.status)
        value = json.loads(response.read())["value"]
        if not isinstance(value, str) or not value.strip():
            raise ValueError("xAI returned an empty client secret")
        return value
    finally:
        conn.close()
