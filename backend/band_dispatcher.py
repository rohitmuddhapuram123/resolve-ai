"""Business BAND outbox dispatch. Scheduler and durable storage are injected."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import UUID

import httpx
from band.client.rest import AsyncRestClient, ChatMessageRequest
from dotenv import dotenv_values

from backend.atlas import IssueType, NextAction, Priority
from backend.band_handshake import LEADING_MENTION, MAX_CONTENT, REST_URL, SEND_TIMEOUT, unique_object, uuid_string
from backend.business_policy import Action
from backend.dispatch_identity import DISPATCH_ID_ROUTES, dispatch_event_key, parse_dispatch_id
from backend.nexus import resolution_result_spec


class DispatchState(StrEnum):
    INVALID = "invalid"
    STALE = "stale"
    UNAVAILABLE = "unavailable"
    SENT = "sent"
    UNCERTAIN = "uncertain"


class FinishOutcome(StrEnum):
    PERSISTED = "persisted"
    STALE = "stale"
    RECEIPT_CONFLICT = "receipt_conflict"


@dataclass(frozen=True, slots=True)
class OutboxClaim:
    event_id: UUID
    event_key: str
    room_id: UUID
    content: str = field(repr=False)
    fence: UUID = field(repr=False)
    expires_at: datetime
    started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DispatchResult:
    state: DispatchState
    receipt_id: UUID | None = None


class OutboxRepository(Protocol):
    async def claim_next(self, now: datetime) -> OutboxClaim | None:
        """Lease one undispatched durable row using a fresh fence."""
        ...

    async def begin_send(self, claim: OutboxClaim, now: datetime) -> bool:
        """Check the fence/expiry and persist the attempt before allowing its sole POST."""
        ...

    async def claim_uncertain(self, now: datetime) -> OutboxClaim | None:
        """Lease reconciliation only, including expired claims with an existing attempt."""
        ...

    async def finish(self, claim: OutboxClaim, result: DispatchResult, now: datetime) -> FinishOutcome:
        """Fence the write and acquire any receipt under the same transaction.

        A conflicting owner leaves this event uncertain. An expired or replaced
        fence writes nothing. A started row must never become sendable again.
        """
        ...


@dataclass(frozen=True, slots=True)
class AgentIdentity:
    agent_id: UUID
    api_key: str = field(repr=False)


def load_dispatcher_identity(
    room_id: UUID, participants: Mapping[str, UUID], *, env_file: Path | None = None,
) -> AgentIdentity:
    """Read the dispatcher credential with process environment precedence."""
    if env_file is None:
        env_file = Path(__file__).resolve().parents[1] / ".env"
    values = {
        **dotenv_values(env_file, encoding="utf-8-sig", interpolate=False),
        **os.environ,
    }
    agent_id = uuid_string(values.get("BAND_DISPATCHER_AGENT_ID"))
    if agent_id is None:
        raise ValueError("Invalid BAND_DISPATCHER_AGENT_ID")
    identifier = UUID(agent_id)
    if (participants.get("dispatcher") != identifier or identifier == room_id
        or any(role != "dispatcher" and agent == identifier for role, agent in participants.items())):
        raise ValueError("BAND dispatcher does not match its distinct route identity")
    key = values.get("BAND_DISPATCHER_API_KEY")
    if not key or len(key) > 512 or not key.isascii() or any(not c.isprintable() or c.isspace() for c in key):
        raise ValueError("Invalid or missing BAND_DISPATCHER_API_KEY")
    return AgentIdentity(identifier, key)


async def verify_dispatcher_identity(room_id: UUID, identity: AgentIdentity) -> None:
    """Verify identity and room access without opening a BAND worker session or sending messages."""
    stage = "identity"
    try:
        async with asyncio.timeout(SEND_TIMEOUT):
            async with httpx.AsyncClient(
                verify=True, follow_redirects=False, trust_env=False, timeout=SEND_TIMEOUT,
            ) as http:
                rest = AsyncRestClient(
                    base_url=REST_URL, api_key=identity.api_key, httpx_client=http, follow_redirects=False,
                )
                options = {"max_retries": 0}
                profile = await rest.agent_api_identity.get_agent_me(request_options=options)
                if uuid_string(profile.data.id) != str(identity.agent_id):
                    raise ValueError("Dispatcher identity mismatch")
                stage = "room membership"
                room = await rest.agent_api_chats.get_agent_chat(str(room_id), request_options=options)
                if uuid_string(room.data.id) != str(room_id):
                    raise ValueError("Dispatcher room mismatch")
    except Exception as error:
        status = getattr(error, "status_code", None)
        detail = f" (HTTP {status})" if type(status) is int else ""
        raise RuntimeError(f"BAND dispatcher {stage} verification failed{detail}") from None


_ROUTES = {
    "INVESTIGATE_CASE": ("atlas", "nexus"),
    "RESOLUTION_RESULT": ("nexus", "atlas"),
    "MONITOR_COMMITMENT": ("nexus", "sentinel"),
    "FOLLOWUP_DUE": ("dispatcher", "sentinel"),
    "VERIFIED": ("sentinel", "atlas"),
    "ESCALATED": ("sentinel", "atlas"),
}
_ATLAS_SUMMARIES = {
    "payment_mismatch": "Captured payment has no associated order after the grace period.",
    "delayed_delivery": "The shipment deadline passed without confirmed delivery.",
}
_CHECKS = {"simulated_refund": "verify_refund_settlement", "simulated_logistics_ticket": "verify_delivery"}


def _now() -> datetime:
    return datetime.now(UTC)


def _instant(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if "T" not in value or at.utcoffset() is None:
        raise ValueError("Invalid BAND timestamp")
    return at


def validate_business_envelope(content: str) -> dict:
    if len(content.encode("utf-8")) > MAX_CONTENT:
        raise ValueError("Invalid BAND envelope")
    body = json.loads(content, object_pairs_hook=unique_object)
    if not isinstance(body, dict) or not isinstance(kind := body.get("message_type"), str) or kind not in _ROUTES:
        raise ValueError("Invalid BAND envelope")
    envelope_fields = {"message_type", "case_id", "correlation_id", "sender", "recipient", "payload"}
    if kind in DISPATCH_ID_ROUTES:
        envelope_fields.add("dispatch_id")
        parse_dispatch_id(body.get("dispatch_id"))
    if body.keys() != envelope_fields:
        raise ValueError("Invalid BAND envelope")
    payload = body["payload"]
    if (_ROUTES.get(kind) != (body["sender"], body["recipient"])
        or not isinstance(payload, dict) or not all(isinstance(value, str) for value in payload.values())
        or any(uuid_string(body[key]) is None for key in ("case_id", "correlation_id"))):
        raise ValueError("Invalid BAND envelope")
    fields = {
        "INVESTIGATE_CASE": {"issue_type", "priority", "evidence_summary", "proposed_next_action"},
        "RESOLUTION_RESULT": {"status", "reason"},
        "MONITOR_COMMITMENT": {"action_id", "reference", "action_type", "promised_action",
                               "responsible_party", "due_at", "next_check_at", "status"},
        "FOLLOWUP_DUE": {"commitment_id", "scheduled_for"},
        "VERIFIED": {"commitment_id", "action_id", "evidence_id", "resolution", "closure_key", "completed_at"},
        "ESCALATED": {"commitment_id", "action_id", "reason"},
    }[kind]
    if kind == "RESOLUTION_RESULT":
        status, requires_action = resolution_result_spec(payload.get("reason", ""))
        if payload.get("status") != status:
            raise ValueError("Invalid resolution result status")
        if requires_action:
            fields |= {"action_id", "action_type"}
    if payload.keys() != fields:
        raise ValueError("Invalid BAND payload")
    if any(uuid_string(payload[key]) is None for key in fields & {"action_id", "reference", "commitment_id", "evidence_id"}):
        raise ValueError("Invalid BAND payload")
    for key in fields & {"due_at", "next_check_at", "scheduled_for", "completed_at"}:
        _instant(payload[key])
    if "action_type" in payload:
        Action(payload["action_type"])
    if kind == "INVESTIGATE_CASE":
        issue = IssueType(payload["issue_type"])
        if (payload["evidence_summary"] != _ATLAS_SUMMARIES[issue]
            or (payload["priority"], payload["proposed_next_action"]) != (
                (Priority.HIGH, NextAction.CHECK_RECONCILIATION) if issue is IssueType.PAYMENT_MISMATCH
                else (Priority.MEDIUM, NextAction.CHECK_COURIER)
            )):
            raise ValueError("Invalid investigation payload")
    elif kind == "MONITOR_COMMITMENT":
        if (payload["promised_action"], payload["responsible_party"], payload["status"]) != (
            _CHECKS[payload["action_type"]], "sentinel", "pending",
        ):
            raise ValueError("Invalid monitoring payload")
    elif kind == "VERIFIED":
        if (payload["resolution"] not in {"refund_settled", "delivery_confirmed"}
            or payload["closure_key"] != f"atlas:close_verified:{body['case_id']}"):
            raise ValueError("Invalid verification payload")
    elif kind == "ESCALATED" and payload["reason"] not in {"failed", "inconsistent", "unavailable", "reminder_limit_reached"}:
        raise ValueError("Invalid escalation payload")
    return body


class BusinessDispatcher:
    def __init__(
        self, repository: OutboxRepository, room_id: UUID, participants: Mapping[str, UUID],
        clients: Mapping[str, AsyncRestClient], *, clock: Callable[[], datetime] = _now,
    ):
        self._repo, self._room, self._clock = repository, room_id, clock
        self._participants, self._clients = dict(participants), dict(clients)

    def _route(self, claim: OutboxClaim) -> tuple[AsyncRestClient, dict, UUID, UUID]:
        if claim.room_id != self._room or any(not uuid_string(str(value)) for value in (
            claim.room_id, claim.event_id, claim.fence,
        )):
            raise ValueError("Invalid BAND room")
        body = validate_business_envelope(claim.content)
        kind = body["message_type"]
        if kind in DISPATCH_ID_ROUTES:
            if claim.event_key != dispatch_event_key(kind, parse_dispatch_id(body["dispatch_id"])):
                raise ValueError("BAND dispatch ID does not match the outbox key")
        elif kind == "FOLLOWUP_DUE":
            payload = body["payload"]
            prefix = f"followup:{payload['commitment_id']}:"
            scheduled = _instant(payload["scheduled_for"]) - datetime(1970, 1, 1, tzinfo=UTC)
            epoch = Decimal(scheduled.days * 86400 + scheduled.seconds) + Decimal(scheduled.microseconds).scaleb(-6)
            if (str(claim.event_id) != body["correlation_id"] or not claim.event_key.startswith(prefix)
                or Decimal(claim.event_key[len(prefix):]) != epoch):
                raise ValueError("Invalid follow-up reservation")
        sender, recipient = (self._participants[body[k]] for k in ("sender", "recipient"))
        if not uuid_string(str(sender)) or not uuid_string(str(recipient)) or sender == recipient:
            raise ValueError("Invalid BAND identities")
        return self._clients[body["sender"]], body, sender, recipient

    async def _finish(self, claim: OutboxClaim, result: DispatchResult) -> DispatchResult:
        outcome = await self._repo.finish(claim, result, self._clock())
        if outcome is FinishOutcome.PERSISTED:
            return result
        if outcome is FinishOutcome.STALE:
            return DispatchResult(DispatchState.STALE)
        if outcome is FinishOutcome.RECEIPT_CONFLICT:
            return DispatchResult(DispatchState.UNCERTAIN)
        raise TypeError("Invalid outbox finish outcome")

    async def _verify_sender(self, client: AsyncRestClient, sender: UUID) -> bool:
        async with asyncio.timeout(SEND_TIMEOUT):
            profile = await client.agent_api_identity.get_agent_me(request_options={"max_retries": 0})
        return profile.data is not None and uuid_string(profile.data.id) == str(sender)

    async def dispatch_next(self) -> DispatchResult | None:
        claim = await self._repo.claim_next(self._clock())
        if claim is None:
            return None
        if claim.started_at is not None or claim.expires_at <= self._clock():
            return DispatchResult(DispatchState.STALE)
        try:
            client, _, sender, recipient = self._route(claim)
            message = ChatMessageRequest(content=claim.content, mentions=[{"id": str(recipient), "kind": "mention"}])
        except (ValueError, TypeError, KeyError, RecursionError, OverflowError, InvalidOperation):
            return await self._finish(claim, DispatchResult(DispatchState.INVALID))
        try:
            verified = await self._verify_sender(client, sender)
        except Exception:
            verified = False
        if not verified:
            return await self._finish(claim, DispatchResult(DispatchState.UNAVAILABLE))
        if not await self._repo.begin_send(claim, self._clock()):
            return DispatchResult(DispatchState.STALE)
        result = DispatchResult(DispatchState.UNCERTAIN)
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                sent = await client.agent_api_messages.create_agent_chat_message(
                    str(self._room), message=message, request_options={"max_retries": 0},
                )
            receipt = sent.data
            receipt_id = uuid_string(receipt.id)
            if receipt.success is True and receipt_id and [r.id for r in receipt.recipients] == [str(recipient)]:
                result = DispatchResult(DispatchState.SENT, UUID(receipt_id))
        except Exception:
            # A failed acknowledgement does not establish that BAND rejected the message.
            pass
        return await self._finish(claim, result)

    async def reconcile_next(self) -> DispatchResult | None:
        claim = await self._repo.claim_uncertain(self._clock())
        if claim is None:
            return None
        if claim.started_at is None or claim.expires_at <= self._clock():
            return DispatchResult(DispatchState.STALE)
        receipt = None
        try:
            client, body, sender, recipient = self._route(claim)
            if await self._verify_sender(client, sender):
                async with asyncio.timeout(SEND_TIMEOUT):
                    receipt = await self._find_receipt(client, claim, body, sender, recipient)
        except Exception:
            pass
        state = DispatchState.SENT if receipt else DispatchState.UNCERTAIN
        return await self._finish(claim, DispatchResult(state, receipt))

    async def _find_receipt(
        self, client: AsyncRestClient, claim: OutboxClaim, body: dict, sender: UUID, recipient: UUID,
    ) -> UUID | None:
        if claim.started_at is None:
            return None
        cursor = None
        matches = set()
        for _ in range(3):
            context = await client.agent_api_context.get_agent_chat_context(
                str(self._room), cursor=cursor, limit=100, request_options={"max_retries": 0},
            )
            for msg in context.data:
                if (msg.sender_type != "Agent" or uuid_string(msg.sender_id) != str(sender)
                    or msg.message_type != "text" or msg.chat_room_id not in (None, str(self._room))
                    or msg.inserted_at is None or msg.inserted_at < claim.started_at):
                    continue
                metadata = msg.metadata.model_dump() if msg.metadata is not None else {}
                mentions = metadata.get("mentions")
                if not isinstance(mentions, list) or len(mentions) != 1 or not isinstance(mentions[0], dict):
                    continue
                if uuid_string(mentions[0].get("id")) != str(recipient) or mentions[0].get("kind") not in (None, "mention"):
                    continue
                try:
                    if validate_business_envelope(LEADING_MENTION.sub("", msg.content, count=1)) == body:
                        matches.add(uuid_string(msg.id))
                except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
                    continue
            if not context.metadata.has_more:
                if len(matches) == 1 and (value := next(iter(matches))) is not None:
                    return UUID(value)
                return None
            cursor = context.metadata.next_cursor
            if not cursor:
                break
        return None


@asynccontextmanager
async def open_dispatcher(
    repository: OutboxRepository, room_id: UUID, participants: Mapping[str, UUID],
    identities: Mapping[str, AgentIdentity], *, transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], datetime] = _now, dispatcher_env_file: Path | None = None,
) -> AsyncIterator[BusinessDispatcher]:
    """Build server-side SDK clients without redirects or ambient proxy credentials."""
    if "dispatcher" in participants and "dispatcher" not in identities:
        identities = {**identities, "dispatcher": load_dispatcher_identity(
            room_id, participants, env_file=dispatcher_env_file,
        )}
    for role, identity in identities.items():
        if (participants.get(role) != identity.agent_id or not identity.api_key
            or not identity.api_key.isascii() or any(not c.isprintable() or c.isspace() for c in identity.api_key)):
            raise ValueError("Invalid BAND sender configuration")
    async with httpx.AsyncClient(
        verify=True, follow_redirects=False, trust_env=False, timeout=SEND_TIMEOUT, transport=transport,
    ) as http:
        clients = {
            role: AsyncRestClient(base_url=REST_URL, api_key=identity.api_key, httpx_client=http, follow_redirects=False)
            for role, identity in identities.items()
        }
        yield BusinessDispatcher(repository, room_id, participants, clients, clock=clock)
