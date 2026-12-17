"""Offline API and PostgREST transport tests using synthetic fixtures."""

import asyncio
import base64
import json
from functools import partial
from uuid import UUID

import httpx
import pytest

from backend import database
from backend.database import CaseStatus, Database, DatabaseConfig, DatabaseUnavailable, Table
from backend.main import create_app
from backend.read_api import Principal, get_database, get_database_config, get_verified_principal

PROJECT = "abcdefghijabcdefghij"
URL = f"https://{PROJECT}.supabase.co"
KEY = "sb_secret_synthetic_fixture"
CUSTOMER = UUID(int=1)
OTHER = UUID(int=2)
RECORD = UUID(int=3)
TIMESTAMP = "2026-12-17T12:00:00+05:30"
RECIPIENT = "synthetic@example.invalid"

CASE = dict(
    id=str(RECORD), customer_id=str(CUSTOMER), order_id=None, payment_id=None,
    issue_type="synthetic_delay", status="detected", priority=None, assigned_agent=None,
    band_room_id=None, resolution_summary=None, created_at=TIMESTAMP, resolved_at=None,
)
ORDER = dict(
    id=str(RECORD), customer_id=str(CUSTOMER), product_name="Synthetic order",
    amount="12.30", currency="INR", status="pending", created_at=TIMESTAMP,
)
ROWS = {
    "cases": CASE,
    "orders": ORDER,
    "customers": {"id": str(CUSTOMER)},
    "agent_logs": dict(
        id=str(RECORD), case_id=str(RECORD), agent_name="Atlas", event_type="detected",
        decision_summary="Synthetic audit event.", created_at=TIMESTAMP, band_message_id=None,
        input_data="private input", output_data="private output",
    ),
    "commitments": dict(
        id=str(RECORD), case_id=str(RECORD), promised_action="Synthetic follow-up",
        responsible_party="Sentinel", due_at=TIMESTAMP, next_check_at=TIMESTAMP,
        status="pending", reminder_count=0, completion_evidence="private evidence",
    ),
    "notifications": dict(
        id=str(RECORD), case_id=str(RECORD), channel="in_app", message="Synthetic notice.",
        status="pending", sent_at=None, created_at=TIMESTAMP, recipient=RECIPIENT,
    ),
}


def get(app, path, **kwargs):
    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            return await client.get(path, **kwargs)

    return asyncio.run(request())


@pytest.fixture
def configure():
    def make(principal=Principal(CUSTOMER, notification_recipient=RECIPIENT), upstream=None):
        config = DatabaseConfig(URL, PROJECT, KEY)
        app = create_app()
        requests = []

        def handle(request):
            requests.append(request)
            assert request.url.host == f"{PROJECT}.supabase.co"
            assert request.headers["apikey"] == KEY
            assert request.headers["accept-profile"] == "public"
            assert "authorization" not in request.headers
            assert request.url.path.startswith("/rest/v1/")
            if upstream is not None:
                return upstream(request)
            if request.method == "HEAD":
                count = 1 if "resolution_evidence" in request.url.params else 2
                return httpx.Response(200, headers={"Content-Range": f"0-0/{count}"})
            assert request.method == "GET"
            return httpx.Response(200, json=[ROWS[request.url.path.rsplit("/", 1)[-1]]])

        async def database_override():
            db = Database(config, transport=httpx.MockTransport(handle))
            try:
                yield db
            finally:
                await db.aclose()

        app.dependency_overrides[get_database_config] = lambda: config
        app.dependency_overrides[get_database] = database_override
        if principal is not None:
            app.dependency_overrides[get_verified_principal] = lambda: principal
        return partial(get, app), requests

    return make


@pytest.mark.parametrize(
    ("path", "tables"),
    [
        ("/cases?status=detected&limit=1&offset=8", ("cases",)),
        (f"/cases/{RECORD}", ("cases",)),
        (f"/cases/{RECORD}/timeline", ("cases", "agent_logs")),
        ("/commitments", ("commitments",)),
        ("/notifications", ("notifications",)),
        (f"/customers/{CUSTOMER}/orders", ("customers", "orders")),
        (f"/orders/{RECORD}", ("orders",)),
    ],
)
def test_customer_routes_use_only_scoped_queries(configure, path, tables):
    client, requests = configure()
    response = client("/api" + path)
    assert response.status_code == 200
    assert [request.url.path.rsplit("/", 1)[-1] for request in requests] == list(tables)
    for table, request in zip(tables, requests, strict=True):
        params = request.url.params
        assert "*" not in params["select"]
        if table in ("cases", "orders"):
            assert params["customer_id"] == f"eq.{CUSTOMER}"
        elif table == "customers":
            assert params["id"] == f"eq.{CUSTOMER}"
            assert params["select"] == "id"
        else:
            assert params["cases.customer_id"] == f"eq.{CUSTOMER}"
            assert "cases!inner()" in params["select"]
    params = requests[-1].url.params
    body = response.json()
    item = body[0] if isinstance(body, list) else body
    assert item["id"] == str(RECORD)
    assert "private" not in response.text and RECIPIENT not in response.text
    if "created_at" in item:
        assert item["created_at"] == "2026-12-17T06:30:00Z"
    if "orders" in tables:
        assert item["amount"] == "12.30"
    if "?" in path:
        assert (params["limit"], params["offset"], params["status"]) == ("1", "8", "eq.detected")
        assert params["order"].endswith(",id.asc")
    if tables[-1] == "notifications":
        assert params["recipient"] == f'eq."{RECIPIENT}"'
    if tables[-1] == "agent_logs":
        assert params["case_id"] == f"eq.{RECORD}"


def test_dashboard_reads_exact_counts_for_verified_admin(configure):
    client, requests = configure(Principal(is_admin=True))
    response = client("/api/dashboard/stats")
    assert response.status_code == 200
    assert response.json() == {
        "total_cases": 16, "cases_by_status": {status.value: 2 for status in CaseStatus},
        "verified_resolutions": 1,
    }
    assert len(requests) == len(CaseStatus) + 1
    assert all(r.method == "HEAD" and r.headers["prefer"] == "count=exact" for r in requests)
    [verified] = [r.url.params for r in requests if "resolution_evidence" in r.url.params]
    assert verified["status"] == "eq.resolved"
    assert verified["resolution_evidence"] == verified["resolved_at"] == "not.is.null"


@pytest.mark.parametrize(
    "path", [f"/cases?customer_id={OTHER}", f"/customers/{OTHER}/orders", "/dashboard/stats"],
)
def test_cross_customer_and_admin_access_denied_before_upstream(configure, path):
    client, requests = configure()
    response = client("/api" + path)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert not requests


def test_header_and_customer_query_cannot_supply_identity(configure):
    client, requests = configure(None)
    response = client(
        f"/api/cases?customer_id={CUSTOMER}",
        headers={"Authorization": "Bearer synthetic", "X-Customer-Id": str(CUSTOMER), "X-Role": "admin"},
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthenticated"
    assert not requests


def test_notifications_require_trusted_recipient_mapping(configure):
    client, requests = configure(Principal(CUSTOMER))
    assert client(f"/api/notifications?recipient={RECIPIENT}").status_code == 403
    assert not requests


@pytest.mark.parametrize(
    "path", [f"/cases/{RECORD}", f"/orders/{RECORD}", f"/cases/{RECORD}/timeline",
             f"/customers/{CUSTOMER}/orders"],
)
def test_missing_or_out_of_scope_record_is_404(configure, path):
    client, requests = configure(upstream=lambda _: httpx.Response(200, json=[]))
    response = client("/api" + path)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert len(requests) == 1


@pytest.mark.parametrize(
    "path", ["/orders/no-uuid", "/cases?limit=101", "/cases?offset=-1", "/commitments?offset=10001",
             "/cases?status=unsupported", "/cases?customer_id=not-a-uuid"],
)
def test_invalid_inputs_return_sanitized_envelope(configure, path):
    client, requests = configure()
    response = client("/api" + path)
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid_request", "message": "Request parameters are invalid."}}
    assert not requests


@pytest.mark.parametrize(
    "upstream",
    [
        lambda _: httpx.Response(301, headers={"Location": "https://outside.invalid/"}),
        lambda _: httpx.Response(500, content=KEY),
        lambda _: httpx.Response(200, content="not JSON"),
        lambda _: httpx.Response(200, json=[{"unexpected": KEY}]),
    ],
)
def test_upstream_failures_are_sanitized_and_never_follow_redirects(configure, upstream):
    client, requests = configure(upstream=upstream)
    response = client("/api/cases")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"
    assert KEY not in response.text
    assert len(requests) == 1


def test_missing_configuration_returns_503_while_health_stays_available(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "_ENV_FILE", tmp_path / ".env")
    for name in ("SUPABASE_URL", "SUPABASE_PROJECT_REF", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.delenv(name, raising=False)
    app = create_app()
    assert get(app, "/api/health").json() == {"service": "resolve-ai", "status": "ok"}
    response = get(app, "/api/cases")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"


@pytest.mark.parametrize("url", [f"http://{PROJECT}.supabase.co", URL + "/rest/v1", URL + "@elsewhere.invalid",
                                 URL + "?redirect=1", "https://zyxwvutsrqzyxwvutsrq.supabase.co"])
def test_configuration_rejects_any_origin_except_pinned_https_project(url):
    with pytest.raises(DatabaseUnavailable):
        DatabaseConfig(url, PROJECT, KEY)


def test_client_loads_backend_config_and_rejects_unapproved_query(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text(f"SUPABASE_URL={URL}\nSUPABASE_PROJECT_REF={PROJECT}\nSUPABASE_SERVICE_ROLE_KEY={KEY}\n")
    monkeypatch.setattr(database, "_ENV_FILE", env)
    for name in ("SUPABASE_URL", "SUPABASE_PROJECT_REF", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = DatabaseConfig.load()
    assert config.url == URL and KEY not in repr(config)

    async def run():
        db = Database(config, transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected request")))
        try:
            with pytest.raises(ValueError):
                await db.read("payments")
            with pytest.raises(ValueError):
                await db.read(Table.CASES, filters={"select": "*"})
            with pytest.raises(ValueError):
                await db.read(Table.CASES, filters={"id": "not.a.uuid"})
        finally:
            await db.aclose()

    asyncio.run(run())


def test_legacy_service_role_uses_bearer_and_anonymous_key_is_rejected():
    def token(role):
        payload = base64.urlsafe_b64encode(json.dumps({"ref": PROJECT, "role": role}).encode()).decode()
        return f'eyJhbGciOiJIUzI1NiJ9.{payload.rstrip("=")}.synthetic_signature'

    key = token("service_role")
    with pytest.raises(DatabaseUnavailable):
        DatabaseConfig(URL, PROJECT, token("anon"))

    def handler(request):
        assert request.headers["authorization"] == f"Bearer {key}"
        assert request.headers["apikey"] == key
        raise httpx.ReadTimeout("private upstream failure")

    async def run():
        db = Database(DatabaseConfig(URL, PROJECT, key), transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(DatabaseUnavailable) as caught:
                await db.read(Table.CASES)
            assert "private" not in str(caught.value) and key not in str(caught.value)
        finally:
            await db.aclose()

    asyncio.run(run())
