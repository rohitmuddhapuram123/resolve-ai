import asyncio

from httpx import ASGITransport, AsyncClient

from backend.main import app


def test_health_returns_service_status() -> None:
    async def check_health_response() -> None:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.get("/api/health")

        assert response.status_code == 200
        assert response.json() == {"service": "resolve-ai", "status": "ok"}

    asyncio.run(check_health_response())
