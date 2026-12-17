"""Offline Supabase Auth and frontend session contract checks."""

import base64
import json
import time
from uuid import UUID

from fastapi.testclient import TestClient
import httpx
import pytest

from backend import read_api
from backend.auth_session import AuthConfig, SupabaseSessionVerifier
from backend.main import create_app

PROJECT = "abcdefghijklmnopqrst"
ORIGIN = f"https://{PROJECT}.supabase.co"
SUBJECT = "10000000-0000-4000-8000-000000000001"
CUSTOMER = "20000000-0000-4000-8000-000000000002"


def token(**overrides):
    claims = dict(iss=ORIGIN + "/auth/v1", aud="authenticated", role="authenticated",
                  exp=int(time.time()) + 60, sub=SUBJECT)
    claims.update(overrides)
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "eyJhbGciOiJIUzI1NiJ9." + encoded + ".fixture"


@pytest.fixture
def auth_client(monkeypatch):
    profile = {"id": SUBJECT, "app_metadata": {"resolveai": {"role": "customer", "customer_id": CUSTOMER}},
               "user_metadata": {"resolveai": {"role": "admin"}}}
    replies = {"status": 200, "calls": 0}

    def provider(request):
        replies["calls"] += 1
        assert request.method == "GET" and str(request.url) == ORIGIN + "/auth/v1/user"
        return httpx.Response(replies["status"], json=profile)

    verifier = SupabaseSessionVerifier(AuthConfig(PROJECT, ORIGIN, "sb_publishable_offline_fixture"),
                                       transport=httpx.MockTransport(provider))
    monkeypatch.setattr(read_api, "get_session_verifier", lambda: verifier)
    app = create_app()
    class FixtureDatabase:
        async def read(self, table, *, filters, limit, offset):
            assert filters["customer_id"] == UUID(CUSTOMER)
            return []
    app.dependency_overrides[read_api.get_database_config] = lambda: None
    app.dependency_overrides[read_api.get_database] = FixtureDatabase
    return TestClient(app), profile, replies


def test_real_identity_route_uses_only_verified_app_metadata(auth_client):
    client, profile, _ = auth_client
    headers = {"Authorization": "Bearer " + token()}
    customer = client.get("/api/me", headers=headers)
    assert customer.status_code == 200 and customer.headers["Cache-Control"] == "no-store"
    assert customer.json() == {"role": "customer", "customer_id": CUSTOMER}
    assert client.get("/api/cases", headers=headers).json() == []
    assert client.get("/api/cases", headers=headers, params={"customer_id": SUBJECT}).status_code == 403
    assert client.get("/api/dashboard/stats", headers=headers).status_code == 403
    profile["app_metadata"]["resolveai"] = {"role": "admin"}
    assert client.get("/api/me", headers=headers).json() == {"role": "admin", "customer_id": None}
    profile["app_metadata"].clear()
    assert client.get("/api/me", headers=headers).status_code == 403


@pytest.mark.parametrize("overrides", [
    {"exp": 1}, {"iss": "https://other.invalid/auth/v1"}, {"aud": "anon"}, {"role": "service_role"},
])
def test_claims_rejected_before_network(auth_client, overrides):
    client, _, replies = auth_client
    response = client.get("/api/me", headers={"Authorization": "Bearer " + token(**overrides)})
    assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer"
    assert replies["calls"] == 0


def test_missing_and_provider_rejected_tokens(auth_client):
    client, _, replies = auth_client
    assert client.get("/api/me").status_code == 401
    replies["status"] = 401
    assert client.get("/api/me", headers={"Authorization": "Bearer " + token()}).status_code == 401


def test_exact_cors_and_opt_in_local_origin(monkeypatch):
    monkeypatch.delenv("RESOLVEAI_ENABLE_LOCAL_FRONTEND", raising=False)
    approved = "https://resolve-ai-seven-black.vercel.app"

    def preflight(client, origin):
        return client.options("/api/me", headers={
            "Origin": origin, "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization",
        })

    client = TestClient(create_app())
    assert preflight(client, approved).headers["Access-Control-Allow-Origin"] == approved
    assert preflight(client, "https://unapproved.invalid").status_code == 400
    assert preflight(client, "http://localhost:5173").status_code == 400
    monkeypatch.setenv("RESOLVEAI_ENABLE_LOCAL_FRONTEND", "true")
    assert preflight(TestClient(create_app()), "http://localhost:5173").status_code == 200
