import asyncio
import base64
import json

import httpx
import pytest

from backend.database import BusinessRPC, Database, DatabaseUnavailable, LocalPostgrestConfig


def test_local_postgrest_uses_loopback_and_its_own_bearer_token():
    payload = base64.urlsafe_b64encode(json.dumps({
        "role": "service_role", "aud": "resolveai-disposable",
    }).encode()).decode().rstrip("=")
    token = f"eyJ0eXAiOiJKV1QifQ.{payload}.synthetic"
    config = LocalPostgrestConfig("http://127.0.0.1:3000", token)
    assert token not in repr(config)
    for unsafe in ("http://localhost:3000", "http://127.0.0.1:3000@invalid.test",
                   "http://127.0.0.1:3000/rest/v1/", "https://example.test"):
        with pytest.raises(DatabaseUnavailable):
            LocalPostgrestConfig(unsafe, token)

    async def run():
        async def gateway(request):
            assert str(request.url) == "http://127.0.0.1:3000/rpc/payment_worker_step"
            assert request.headers["authorization"] == "Bearer " + token
            assert "apikey" not in request.headers
            return httpx.Response(200, content="null")

        db = Database(config, transport=httpx.MockTransport(gateway))
        try:
            assert await db.business_rpc(BusinessRPC.PAYMENT_STEP, {}) is None
        finally:
            await db.aclose()

    asyncio.run(run())
