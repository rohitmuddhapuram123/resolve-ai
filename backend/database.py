"""Server-side read access to the ResolveAI Supabase Data API."""

import asyncio
import base64
import binascii
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from uuid import UUID

import httpx
from dotenv import dotenv_values

MAX_LIMIT = 100
MAX_OFFSET = 10_000
_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
_PROJECT_REF = re.compile(r"[a-z0-9]{20}")
_SECRET = re.compile(r"sb_secret_[A-Za-z0-9_-]+")
_LEGACY_KEY = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_RECIPIENT = re.compile(r"[A-Za-z0-9@._+%-]{1,254}")


class DatabaseUnavailable(Exception):
    """Configuration or the upstream read is unavailable."""


class BusinessEvidenceConflict(Exception):
    """The evidence UUID or logical key already has a different record."""


class BusinessTransactionRejected(DatabaseUnavailable):
    def __init__(self, code: str):
        super().__init__("Business transaction was rejected")
        self.code = code


def valid_recipient(value: str | None) -> bool:
    return value is not None and _RECIPIENT.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    url: str
    project_ref: str
    key: str = field(repr=False)

    def __post_init__(self) -> None:
        if not _PROJECT_REF.fullmatch(self.project_ref):
            raise DatabaseUnavailable
        expected_url = f"https://{self.project_ref}.supabase.co"
        if self.url not in (expected_url, f"{expected_url}/"):
            raise DatabaseUnavailable
        if len(self.key) > 4096:
            raise DatabaseUnavailable
        if _SECRET.fullmatch(self.key):
            return
        if not _LEGACY_KEY.fullmatch(self.key):
            raise DatabaseUnavailable
        # Filter out misconfigured legacy keys locally. Supabase verifies the signature.
        encoded = self.key.split(".")[1]
        try:
            claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        except (ValueError, binascii.Error):
            raise DatabaseUnavailable from None
        if not isinstance(claims, dict) or claims.get("role") != "service_role" or claims.get("ref") != self.project_ref:
            raise DatabaseUnavailable

    @classmethod
    def load(cls) -> "DatabaseConfig":
        try:
            values = dotenv_values(_ENV_FILE, encoding="utf-8-sig", interpolate=False)
        except OSError:
            raise DatabaseUnavailable from None

        def value(name: str) -> str:
            return os.environ.get(name, values.get(name) or "")

        return cls(value("SUPABASE_URL"), value("SUPABASE_PROJECT_REF"), value("SUPABASE_SERVICE_ROLE_KEY"))


@dataclass(frozen=True, slots=True)
class LocalPostgrestConfig:
    """Explicit worker-only connection for a disposable PostgREST instance."""

    url: str
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        address = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?", self.url)
        if address is None or int(address[1]) > 65535 or len(self.token) > 4096 or not _LEGACY_KEY.fullmatch(self.token):
            raise DatabaseUnavailable
        encoded = self.token.split(".")[1]
        try:
            claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        except (ValueError, binascii.Error):
            raise DatabaseUnavailable from None
        # PostgREST verifies the JWT signature and expiration. Reject production
        # Supabase JWTs before sending any Authorization header over loopback.
        if (not isinstance(claims, dict) or claims.get("role") != "service_role"
            or claims.get("aud") != "resolveai-disposable" or "ref" in claims):
            raise DatabaseUnavailable


class CaseStatus(StrEnum):
    DETECTED = "detected"
    INVESTIGATING = "investigating"
    ACTION_EXECUTED = "action_executed"
    AWAITING_VERIFICATION = "awaiting_verification"
    RESOLVED = "resolved"
    ESCALATED = "escalated"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"


class Table(StrEnum):
    CASES = "cases"
    LOGS = "agent_logs"
    COMMITMENTS = "commitments"
    NOTIFICATIONS = "notifications"
    ORDERS = "orders"
    CUSTOMERS = "customers"


class _EvidenceRPC(StrEnum):
    RECORD = "record_business_evidence"
    SUBJECT = "read_business_subject"
    COMPLETION = "read_business_completion"


class BusinessRPC(StrEnum):
    RECOVERED_OUTBOX_CLAIM = "claim_band_outbox"
    RECOVERED_OUTBOX_RECONCILE = "claim_uncertain_band_outbox"
    RECOVERED_OUTBOX_BEGIN = "begin_band_send"
    RECOVERED_OUTBOX_FINISH = "finish_band_dispatch"
    OUTBOX_CLAIM = 'payment_outbox_claim'
    OUTBOX_BEGIN = 'payment_outbox_begin'
    OUTBOX_FINISH = 'payment_outbox_finish'
    FOLLOWUP_ADMIT = "payment_followup_admit"
    PAYMENT_SCOPE = "payment_check_scope"
    PAYMENT_MEMORY_TAKE = "payment_memory_take"
    PAYMENT_STEP = "payment_worker_step"
    SIMULATE_SETTLEMENT = "payment_simulate_settlement"
    ATLAS_CLAIM = "claim_atlas_payment_event"
    ATLAS_CASE = "get_atlas_payment_case"
    ATLAS_FINISH = "finish_atlas_payment_event"
    NEXUS_ADMIT = "admit_nexus_payment_delivery"
    LIFECYCLE_ADMIT = "admit_payment_lifecycle_delivery"
    CLOSED_OUTCOME = "read_closed_payment_outcome"
    RETENTION_CLAIM = "claim_payment_outcome_retention"
    RETENTION_FINISH = "finish_payment_outcome_retention"


# Column selections, filter names and ordering are defined by the application.
_READS = {
    Table.CASES: (
        "id,customer_id,order_id,payment_id,issue_type,status,priority,assigned_agent,"
        "band_room_id,resolution_summary,created_at,resolved_at",
        ("id", "customer_id", "status"), "created_at.desc.nullslast,id.asc",
    ),
    Table.LOGS: (
        "id,case_id,agent_name,event_type,decision_summary,created_at,band_message_id",
        ("case_id", "cases.customer_id"), "created_at.asc.nullslast,id.asc",
    ),
    Table.COMMITMENTS: (
        "id,case_id,promised_action,responsible_party,due_at,next_check_at,status,reminder_count",
        ("cases.customer_id",), "next_check_at.asc,id.asc",
    ),
    Table.NOTIFICATIONS: (
        "id,case_id,channel,message,status,sent_at,created_at",
        ("cases.customer_id", "recipient"), "created_at.desc.nullslast,id.asc",
    ),
    Table.ORDERS: (
        "id,customer_id,product_name,amount,currency,status,created_at",
        ("id", "customer_id"), "created_at.desc.nullslast,id.asc",
    ),
    Table.CUSTOMERS: ("id", ("id",), "id.asc"),
}


class Database:
    def __init__(self, config: DatabaseConfig | LocalPostgrestConfig, *,
                 transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Accept-Profile": "public", "Accept": "application/json"}
        if isinstance(config, LocalPostgrestConfig):
            headers["Authorization"] = f"Bearer {config.token}"
            base_url = f"{config.url.rstrip('/')}/"
        else:
            headers["apikey"] = config.key
            if _LEGACY_KEY.fullmatch(config.key):
                headers["Authorization"] = f"Bearer {config.key}"
            base_url = f"{config.url.rstrip('/')}/rest/v1/"
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(5, connect=3),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _rpc(self, operation: _EvidenceRPC | BusinessRPC, arguments: dict) -> object:
        try:
            async with asyncio.timeout(8):
                response = await self._client.post(f"rpc/{operation.value}", json=arguments)
        except (httpx.HTTPError, TimeoutError):
            raise DatabaseUnavailable from None
        if response.status_code == 409 and operation is _EvidenceRPC.RECORD:
            raise BusinessEvidenceConflict
        if response.status_code != 200:
            if isinstance(operation, BusinessRPC):
                try:
                    body = response.json()
                except ValueError:
                    raise DatabaseUnavailable from None
                if isinstance(body, dict) and body.get("code") in ("P7501", "P7502", "23514"):
                    raise BusinessTransactionRejected(body["code"])
            raise DatabaseUnavailable
        try:
            return response.json(parse_float=Decimal)
        except ValueError:
            raise DatabaseUnavailable from None

    async def record_business_evidence(self, record: dict) -> str:
        result = await self._rpc(_EvidenceRPC.RECORD, {"p_evidence": record})
        if not isinstance(result, str):
            raise DatabaseUnavailable
        return result

    async def read_business_subject(
        self, customer_id: UUID, *, payment_id: UUID | None = None, shipment_id: UUID | None = None,
    ) -> dict | None:
        if ((payment_id is None) == (shipment_id is None)
            or not all(isinstance(value, UUID) and value.int for value in (customer_id, payment_id or shipment_id))):
            raise ValueError("Expected one business subject and its customer")
        result = await self._rpc(_EvidenceRPC.SUBJECT, {
            "p_customer_id": str(customer_id),
            "p_payment_id": str(payment_id) if payment_id is not None else None,
            "p_shipment_id": str(shipment_id) if shipment_id is not None else None,
        })
        if result is not None and not isinstance(result, dict):
            raise DatabaseUnavailable
        return result

    async def read_business_completion(self, action_id: UUID) -> dict | None:
        if not isinstance(action_id, UUID) or not action_id.int:
            raise ValueError("Expected a business action UUID")
        result = await self._rpc(_EvidenceRPC.COMPLETION, {"p_action_id": str(action_id)})
        if result is not None and not isinstance(result, dict):
            raise DatabaseUnavailable
        return result

    async def business_rpc(self, operation: BusinessRPC, arguments: dict) -> object:
        if not isinstance(operation, BusinessRPC):
            raise ValueError("Invalid business RPC")
        return await self._rpc(operation, arguments)

    async def require_business_rpcs(self, operations: tuple[BusinessRPC, ...]) -> None:
        """Check RPC discovery without calling a state-changing endpoint."""
        try:
            async with asyncio.timeout(8):
                response = await self._client.get("", headers={"Accept": "application/openapi+json"})
            if response.status_code != 200:
                raise DatabaseUnavailable
            schema = response.json()
        except (httpx.HTTPError, TimeoutError, ValueError):
            raise DatabaseUnavailable from None
        paths = schema.get("paths") if isinstance(schema, dict) else None
        if not isinstance(paths, dict):
            raise DatabaseUnavailable
        for operation in operations:
            path = paths.get(f"/rpc/{operation.value}")
            if not isinstance(path, dict) or not isinstance(path.get("post"), dict):
                raise DatabaseUnavailable

    async def _request(self, method: str, table: Table, params: dict[str, str],
                       *, count: bool = False) -> httpx.Response:
        try:
            async with asyncio.timeout(8):
                response = await self._client.request(
                    method, table.value, params=params,
                    headers={"Prefer": "count=exact"} if count else None,
                )
        except (httpx.HTTPError, TimeoutError):
            raise DatabaseUnavailable from None
        if response.status_code not in (200, 206):
            raise DatabaseUnavailable
        return response

    async def read(
        self, table: Table, *, filters: Mapping[str, UUID | CaseStatus | str] | None = None,
        limit: int = 20, offset: int = 0,
    ) -> list[dict]:
        if not isinstance(table, Table) or not 1 <= limit <= MAX_LIMIT or not 0 <= offset <= MAX_OFFSET:
            raise ValueError("Invalid database query")
        columns, allowed, order = _READS[table]
        params = {"select": columns, "order": order, "limit": str(limit), "offset": str(offset)}
        for name, value in (filters or {}).items():
            if name not in allowed:
                raise ValueError("Invalid database filter")
            if name == "status" and isinstance(value, CaseStatus):
                params[name] = f"eq.{value.value}"
            elif name == "recipient" and isinstance(value, str) and valid_recipient(value):
                params[name] = f'eq."{value}"'
            elif name not in ("status", "recipient") and isinstance(value, UUID):
                params[name] = f"eq.{value}"
            else:
                raise ValueError("Invalid database filter")
        if "cases.customer_id" in params:
            params["select"] += ",cases!inner()"
        response = await self._request("GET", table, params)
        try:
            rows = response.json(parse_float=Decimal)
        except ValueError:
            raise DatabaseUnavailable from None
        if not isinstance(rows, list) or len(rows) > limit or any(not isinstance(row, dict) for row in rows):
            raise DatabaseUnavailable
        return rows

    async def count_cases(self, status: CaseStatus, *, verified: bool = False) -> int:
        params = {"select": "id", "status": f"eq.{status.value}"}
        if verified:
            params.update(resolution_evidence="not.is.null", resolved_at="not.is.null")
        response = await self._request("HEAD", Table.CASES, params, count=True)
        count = re.fullmatch(r"(?:\*|\d+-\d+)/(\d{1,19})", response.headers.get("Content-Range", ""))
        if count is None:
            raise DatabaseUnavailable
        return int(count[1])
