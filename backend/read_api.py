"""Typed read endpoints. Identity must be supplied by a trusted server-side verifier."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC
from decimal import Decimal
from typing import Annotated, Literal, TypeVar, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, AwareDatetime, BaseModel, ValidationError

from backend.auth_session import AuthConfig, InvalidSession, SupabaseSessionVerifier, require_token_shape
from backend.database import (
    MAX_LIMIT, MAX_OFFSET, CaseStatus, Database, DatabaseConfig, DatabaseUnavailable, Table,
    valid_recipient,
)

Timestamp = Annotated[AwareDatetime, AfterValidator(lambda value: value.astimezone(UTC))]


class Case(BaseModel):
    id: UUID
    customer_id: UUID
    order_id: UUID | None
    payment_id: UUID | None
    issue_type: str
    status: CaseStatus
    priority: str | None
    assigned_agent: str | None
    band_room_id: str | None
    resolution_summary: str | None
    created_at: Timestamp | None
    resolved_at: Timestamp | None


class TimelineEvent(BaseModel):
    id: UUID
    case_id: UUID
    agent_name: str
    event_type: str
    decision_summary: str | None
    created_at: Timestamp | None
    band_message_id: str | None


class Commitment(BaseModel):
    id: UUID
    case_id: UUID
    promised_action: str
    responsible_party: str
    due_at: Timestamp
    next_check_at: Timestamp
    status: str | None
    reminder_count: int | None


class Notification(BaseModel):
    id: UUID
    case_id: UUID
    channel: str | None
    message: str
    status: str | None
    sent_at: Timestamp | None
    created_at: Timestamp | None


class Order(BaseModel):
    id: UUID
    customer_id: UUID
    product_name: str
    amount: Decimal
    currency: str | None
    status: str
    created_at: Timestamp | None


class DashboardStats(BaseModel):
    total_cases: int
    cases_by_status: dict[CaseStatus, int]
    verified_resolutions: int


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorEnvelope(BaseModel):
    error: ErrorDetail


class ReadError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message


def error_response(status: int, code: str, message: str) -> JSONResponse:
    envelope = ErrorEnvelope(error=ErrorDetail(code=code, message=message))
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(status_code=status, content=envelope.model_dump(), headers=headers)


async def read_error(_: Request, error: ReadError) -> JSONResponse:
    return error_response(error.status, error.code, error.message)


async def database_error(_: Request, error: DatabaseUnavailable) -> JSONResponse:
    return error_response(503, "database_unavailable", "Database is unavailable.")


async def validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
    return error_response(422, "invalid_request", "Request parameters are invalid.")


@dataclass(frozen=True, slots=True)
class Principal:
    """Authorization data from a verified identity and server-owned account mapping."""

    customer_id: UUID | None = None
    is_admin: bool = False
    notification_recipient: str | None = None


bearer = HTTPBearer(auto_error=False, bearerFormat="JWT")


def get_session_verifier() -> SupabaseSessionVerifier:
    return SupabaseSessionVerifier(AuthConfig.load())


async def get_verified_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Principal:
    if credentials is None:
        raise ReadError(401, "unauthenticated", "Verified authentication is required.")
    try:
        require_token_shape(credentials.credentials)
        user = await get_session_verifier().verify(credentials.credentials)
    except InvalidSession:
        raise ReadError(401, "unauthenticated", "Verified authentication is required.") from None
    metadata = user.get("app_metadata")
    mapping = metadata.get("resolveai") if isinstance(metadata, dict) else None
    if not isinstance(mapping, dict):
        raise forbidden()
    role = mapping.get("role")
    if role == "admin" and mapping.get("customer_id") is None:
        return Principal(is_admin=True)
    if role == "customer":
        try:
            customer = UUID(mapping["customer_id"])
            if customer.int:
                return Principal(customer_id=customer, notification_recipient=str(customer))
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
    raise forbidden()


async def get_database_config() -> DatabaseConfig:
    return DatabaseConfig.load()


Config = Annotated[DatabaseConfig, Depends(get_database_config)]
Identity = Annotated[Principal, Depends(get_verified_principal)]


async def get_database(config: Config) -> AsyncIterator[Database]:
    database = Database(config)
    try:
        yield database
    finally:
        await database.aclose()


class IdentityResponse(BaseModel):
    role: Literal["customer", "admin"]
    customer_id: UUID | None


identity_router = APIRouter(
    responses={status: {"model": ErrorEnvelope} for status in (401, 403, 503)},
)


@identity_router.get("/me")
async def get_identity(principal: Identity, response: Response) -> IdentityResponse:
    response.headers["Cache-Control"] = "no-store"
    return IdentityResponse(role="admin" if principal.is_admin else "customer", customer_id=principal.customer_id)


DB = Annotated[Database, Depends(get_database)]
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
Offset = Annotated[int, Query(ge=0, le=MAX_OFFSET)]
Row = TypeVar("Row", bound=BaseModel)

router = APIRouter(
    dependencies=[Depends(get_database_config)],
    responses={status: {"model": ErrorEnvelope} for status in (401, 403, 404, 422, 503)},
)


def forbidden() -> ReadError:
    return ReadError(403, "forbidden", "Access is forbidden.")


def customer_scope(principal: Principal, requested: UUID | None = None) -> UUID | None:
    if principal.is_admin is True:
        return requested
    if not isinstance(principal.customer_id, UUID):
        raise forbidden()
    if requested is not None and requested != principal.customer_id:
        raise forbidden()
    return principal.customer_id


def customer_filter(customer_id: UUID | None, column: str = "customer_id") -> dict[str, UUID]:
    return {column: customer_id} if customer_id is not None else {}


def parse_rows(model: type[Row], rows: list[dict]) -> list[Row]:
    try:
        return [model.model_validate(row) for row in rows]
    except ValidationError:
        raise DatabaseUnavailable from None


def one(rows: list[Row]) -> Row:
    if not rows:
        raise ReadError(404, "not_found", "Record was not found.")
    return rows[0]


async def find_case(db: Database, principal: Principal, id: UUID) -> Case:
    filters = {"id": id, **customer_filter(customer_scope(principal))}
    return one(parse_rows(Case, await db.read(Table.CASES, filters=filters, limit=1)))


@router.get("/cases")
async def list_cases(
    principal: Identity, db: DB, status: CaseStatus | None = None, customer_id: UUID | None = None,
    limit: Limit = 20, offset: Offset = 0,
) -> list[Case]:
    filters: dict[str, UUID | CaseStatus] = {}
    filters.update(customer_filter(customer_scope(principal, customer_id)))
    if status is not None:
        filters["status"] = status
    return parse_rows(Case, await db.read(Table.CASES, filters=filters, limit=limit, offset=offset))


@router.get("/cases/{id}")
async def case_detail(id: UUID, principal: Identity, db: DB) -> Case:
    return await find_case(db, principal, id)


@router.get("/cases/{id}/timeline")
async def case_timeline(
    id: UUID, principal: Identity, db: DB, limit: Limit = 20, offset: Offset = 0,
) -> list[TimelineEvent]:
    await find_case(db, principal, id)
    filters = {"case_id": id, **customer_filter(customer_scope(principal), "cases.customer_id")}
    return parse_rows(TimelineEvent, await db.read(Table.LOGS, filters=filters, limit=limit, offset=offset))


@router.get("/commitments")
async def list_commitments(
    principal: Identity, db: DB, limit: Limit = 20, offset: Offset = 0,
) -> list[Commitment]:
    filters = customer_filter(customer_scope(principal), "cases.customer_id")
    return parse_rows(Commitment, await db.read(Table.COMMITMENTS, filters=filters, limit=limit, offset=offset))


@router.get("/notifications")
async def list_notifications(
    principal: Identity, db: DB, limit: Limit = 20, offset: Offset = 0,
) -> list[Notification]:
    scope = customer_scope(principal)
    filters: dict[str, UUID | str] = {}
    filters.update(customer_filter(scope, "cases.customer_id"))
    if scope is not None:
        recipient = principal.notification_recipient
        if recipient is None or not valid_recipient(recipient):
            raise forbidden()
        filters["recipient"] = recipient
    return parse_rows(Notification, await db.read(Table.NOTIFICATIONS, filters=filters, limit=limit, offset=offset))


@router.get("/dashboard/stats")
async def dashboard_stats(principal: Identity, db: DB) -> DashboardStats:
    if principal.is_admin is not True:
        raise forbidden()
    counts = await asyncio.gather(
        *(db.count_cases(status) for status in CaseStatus),
        db.count_cases(CaseStatus.RESOLVED, verified=True),
        return_exceptions=True,
    )
    if not all(isinstance(count, int) for count in counts):
        raise DatabaseUnavailable
    values = cast(list[int], counts)
    by_status = dict(zip(CaseStatus, values[:-1], strict=True))
    return DashboardStats(
        total_cases=sum(by_status.values()), cases_by_status=by_status, verified_resolutions=values[-1],
    )


@router.get("/customers/{id}/orders")
async def customer_orders(
    id: UUID, principal: Identity, db: DB, limit: Limit = 20, offset: Offset = 0,
) -> list[Order]:
    customer_scope(principal, id)
    if not await db.read(Table.CUSTOMERS, filters={"id": id}, limit=1):
        raise ReadError(404, "not_found", "Record was not found.")
    return parse_rows(Order, await db.read(Table.ORDERS, filters={"customer_id": id}, limit=limit, offset=offset))


@router.get("/orders/{id}")
async def order_detail(id: UUID, principal: Identity, db: DB) -> Order:
    filters = {"id": id, **customer_filter(customer_scope(principal))}
    return one(parse_rows(Order, await db.read(Table.ORDERS, filters=filters, limit=1)))
