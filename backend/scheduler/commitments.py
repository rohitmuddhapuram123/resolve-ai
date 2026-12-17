"""Backend-only PostgREST transport. No BAND credentials or agent calls here."""
import http.client
import json
import os
import re
import ssl
from collections.abc import Callable
from uuid import UUID

Rpc = Callable[[str, dict[str, str]], str | None]


def configured_rpc() -> Rpc:
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not key or not re.fullmatch(r"https://[a-z0-9-]+\.supabase\.co", url):
        raise RuntimeError("Trusted Supabase server configuration required")
    host = url.removeprefix("https://")
    context = ssl.create_default_context()

    def call(name: str, args: dict[str, str]) -> str | None:
        if name not in {"reserve_followup", "begin_followup", "record_unresolved_followup"}:
            raise ValueError("Unsupported RPC")
        headers = {"apikey": key, "Content-Type": "application/json"}
        if not key.startswith("sb_secret_"):
            headers["Authorization"] = "Bearer " + key
        conn = http.client.HTTPSConnection(host, timeout=6, context=context)
        try:
            conn.request("POST", "/rest/v1/rpc/" + name, json.dumps(args), headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("Follow-up RPC unavailable")
            result = json.loads(response.read(1024))
            if result is not None and not isinstance(result, str):
                raise ValueError("Invalid RPC response")
            return result
        finally:
            conn.close()

    return call


def poll(rpc: Rpc) -> int:
    """Reserve at most ten new slots. Delivery and retries belong to the dispatcher."""
    count = 0
    for _ in range(10):
        event = rpc("reserve_followup", {})
        if event is None:
            break
        UUID(event)
        count += 1
    return count
