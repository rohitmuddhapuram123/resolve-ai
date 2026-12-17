"""Sentinel BAND admission and deterministic commitment verification."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from band.core import PlatformMessage

from backend.band_handshake import LEADING_MENTION, MAX_CONTENT, Role, unique_object, uuid_string
from backend.business_policy import Action
from backend.memory import VerifiedResolution

MAX_REMINDERS = 3
_CHECKS = {Action.REFUND: "verify_refund_settlement", Action.LOGISTICS_TICKET: "verify_delivery"}


class InvalidMonitorMessage(ValueError):
    """Unauthenticated or invalid BAND input. No room reply is generated."""


class MonitoringUnavailable(Exception):
    """A repository transaction could not complete safely."""


@dataclass(frozen=True, slots=True)
class SentinelScope:
    room_id: UUID
    nexus_id: UUID
    sentinel_id: UUID
    dispatcher_id: UUID

    def __post_init__(self) -> None:
        ids = (self.room_id, self.nexus_id, self.sentinel_id, self.dispatcher_id)
        if any(not isinstance(value, UUID) or not value.int for value in ids) or len(set(ids)) != len(ids):
            raise ValueError("Invalid Sentinel BAND scope")


@dataclass(frozen=True, slots=True)
class Delivery:
    transport_id: UUID
    case_id: UUID
    correlation_id: UUID
    room_id: UUID


@dataclass(frozen=True, slots=True)
class MonitorRequest:
    delivery: Delivery
    action_id: UUID
    reference: UUID
    kind: Action
    due_at: datetime
    next_check_at: datetime


@dataclass(frozen=True, slots=True)
class FollowupRequest:
    delivery: Delivery
    commitment_id: UUID
    scheduled_for: datetime

    @property
    def reservation_id(self) -> UUID:
        return self.delivery.correlation_id


def _uuid(value: object) -> UUID:
    canonical = uuid_string(value)
    if canonical is None:
        raise ValueError("Invalid UUID")
    return UUID(canonical)


def _utc(value: object) -> datetime:
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("Invalid timestamp")
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("Invalid timestamp")
    return timestamp.astimezone(UTC)


def parse_message(message: PlatformMessage, scope: SentinelScope) -> MonitorRequest | FollowupRequest:
    metadata = message.metadata
    mentions = metadata.get("mentions") if isinstance(metadata, dict) else None
    if (
        message.sender_type != "Agent" or message.message_type != "text"
        or uuid_string(message.room_id) != str(scope.room_id)
        or not isinstance(mentions, list) or len(mentions) != 1 or not isinstance(mentions[0], dict)
        or uuid_string(mentions[0].get("id")) != str(scope.sentinel_id)
        or mentions[0].get("kind") not in (None, "mention")
    ):
        raise InvalidMonitorMessage("Untrusted BAND metadata")

    content = message.content
    if not isinstance(content, str) or len(content) > MAX_CONTENT:
        raise InvalidMonitorMessage("Invalid monitoring envelope")
    try:
        if len(content.encode("utf-8")) > MAX_CONTENT:
            raise ValueError
        body = json.loads(LEADING_MENTION.sub("", content, count=1), object_pairs_hook=unique_object)
        if not isinstance(body, dict) or body.keys() != {
            "message_type", "case_id", "correlation_id", "sender", "recipient", "payload",
        }:
            raise ValueError
        if body["recipient"] != "sentinel" or not isinstance(body["payload"], dict):
            raise ValueError
        delivery = Delivery(_uuid(message.id), _uuid(body["case_id"]), _uuid(body["correlation_id"]), scope.room_id)
        sender = _uuid(message.sender_id)
        payload = body["payload"]
        if (body["message_type"], body["sender"], sender) == ("MONITOR_COMMITMENT", Role.NEXUS, scope.nexus_id):
            if payload.keys() != {
                "action_id", "reference", "action_type", "promised_action", "responsible_party",
                "due_at", "next_check_at", "status",
            }:
                raise ValueError
            kind = Action(payload["action_type"])
            if (payload["promised_action"], payload["responsible_party"], payload["status"]) != (
                _CHECKS[kind], "sentinel", "pending",
            ):
                raise ValueError
            return MonitorRequest(
                delivery, _uuid(payload["action_id"]), _uuid(payload["reference"]), kind,
                _utc(payload["due_at"]), _utc(payload["next_check_at"]),
            )
        if (body["message_type"], body["sender"], sender) == (
            "FOLLOWUP_DUE", "dispatcher", scope.dispatcher_id,
        ) and payload.keys() == {"commitment_id", "scheduled_for"}:
            return FollowupRequest(delivery, _uuid(payload["commitment_id"]), _utc(payload["scheduled_for"]))
    except (ValueError, OverflowError, RecursionError):
        raise InvalidMonitorMessage("Invalid monitoring envelope") from None
    raise InvalidMonitorMessage("Unauthorized monitoring message")


@dataclass(frozen=True, slots=True)
class Commitment:
    id: UUID
    room_id: UUID
    case_id: UUID
    correlation_id: UUID
    action_id: UUID
    reference: UUID
    kind: Action
    customer_id: UUID
    subject_id: UUID
    order_id: UUID | None
    accepted_at: datetime
    due_at: datetime
    next_check_at: datetime
    reminder_count: int
    status: str = "pending"


@dataclass(frozen=True, slots=True)
class FollowupClaim:
    commitment: Commitment
    fence: UUID = field(repr=False)
    reservation_id: UUID


class EvidenceState(StrEnum):
    COMPLETED = "completed"
    PENDING = "pending"
    FAILED = "failed"
    INCONSISTENT = "inconsistent"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class CompletionEvidence:
    """Read from simulator records with the authoritative subject relationships."""

    id: UUID
    action_id: UUID
    reference: UUID
    customer_id: UUID
    subject_id: UUID
    order_id: UUID | None
    status: str
    completed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class VerifiedOutcome:
    case_id: UUID
    commitment_id: UUID
    action_id: UUID
    evidence_id: UUID
    completed_at: datetime
    resolution: VerifiedResolution

    @property
    def closure_key(self) -> str:
        return f"atlas:close_verified:{self.case_id}"


class MonitorState(StrEnum):
    REGISTERED = "registered"
    IGNORED = "ignored"
    WAITING = "waiting"
    REMINDER = "reminder"
    VERIFIED = "verified"
    ESCALATED = "escalated"


@dataclass(frozen=True, slots=True)
class MonitorResult:
    state: MonitorState
    commitment_id: UUID | None = None
    evidence: EvidenceState | None = None
    idempotency_key: str | None = None
    reminder_number: int | None = None
    verification: VerifiedOutcome | None = None
    band_message: str | None = None


class MonitoringRepository(Protocol):
    async def register(self, request: MonitorRequest) -> UUID | None:
        """Validate against the persisted accepted Nexus action and case dispatch.

        Match room, IDs, kind, reference and schedule before atomically registering
        a pending commitment once per action and check. None means no admission.
        """
        ...

    async def claim_followup(self, request: FollowupRequest, now: datetime) -> FollowupClaim | None:
        """Claim the persisted reservation ID under a fence; retain the commitment's workflow ID."""
        ...

    async def load_completion(self, commitment: Commitment) -> CompletionEvidence | None:
        """Read authoritative simulated completion and ownership independently of BAND."""
        ...

    async def finish(
        self, claim: FollowupClaim, result: MonitorResult, now: datetime,
    ) -> bool:
        """Recheck the claim, evidence and snapshot atomically; return False if stale.

        Persist commitment, audit, and any notification or BAND outbox entry together.
        Advance pending schedules with the scheduler-owned cadence and never close cases here.
        """
        ...


_REFUND_PENDING = {"pending", "processing"}
_SHIPMENT_PENDING = {"pending", "processing", "shipped", "in_transit", "out_for_delivery", "delayed"}


def classify(commitment: Commitment, evidence: CompletionEvidence | None, now: datetime) -> EvidenceState:
    if evidence is None:
        return EvidenceState.UNAVAILABLE
    if (
        not isinstance(evidence.id, UUID) or not evidence.id.int
        or (evidence.action_id, evidence.reference, evidence.customer_id, evidence.subject_id, evidence.order_id)
        != (commitment.action_id, commitment.reference, commitment.customer_id, commitment.subject_id, commitment.order_id)
    ):
        return EvidenceState.INCONSISTENT
    completed = "settled" if commitment.kind is Action.REFUND else "delivered"
    if evidence.status == completed:
        at = evidence.completed_at
        if not isinstance(at, datetime) or at.utcoffset() is None or not commitment.accepted_at <= at <= now:
            return EvidenceState.INCONSISTENT
        return EvidenceState.COMPLETED
    if evidence.completed_at is not None:
        return EvidenceState.INCONSISTENT
    if evidence.status in {"failed", "cancelled"} or (
        commitment.kind is Action.LOGISTICS_TICKET and evidence.status == "returned"
    ):
        return EvidenceState.FAILED
    pending = _REFUND_PENDING if commitment.kind is Action.REFUND else _SHIPMENT_PENDING
    return EvidenceState.PENDING if evidence.status in pending else EvidenceState.UNAVAILABLE


def _draft(commitment: Commitment, kind: str, payload: dict[str, str]) -> str:
    content = json.dumps({
        "message_type": kind, "case_id": str(commitment.case_id), "correlation_id": str(commitment.correlation_id),
        "sender": "sentinel", "recipient": Role.ATLAS, "payload": payload,
    }, separators=(",", ":"))
    if len(content.encode("utf-8")) > MAX_CONTENT:
        raise ValueError("Monitoring message exceeds the BAND transport limit")
    return content


def _decide(commitment: Commitment, evidence: CompletionEvidence | None, now: datetime) -> MonitorResult:
    state = classify(commitment, evidence, now)
    cid = commitment.id
    payload = {"commitment_id": str(cid), "action_id": str(commitment.action_id)}
    if state is EvidenceState.COMPLETED and evidence is not None and evidence.completed_at is not None:
        resolution = (
            VerifiedResolution.REFUND_SETTLED if commitment.kind is Action.REFUND
            else VerifiedResolution.DELIVERY_CONFIRMED
        )
        verified = VerifiedOutcome(commitment.case_id, cid, commitment.action_id, evidence.id,
                                   evidence.completed_at, resolution)
        payload.update(
            evidence_id=str(evidence.id), resolution=resolution.value, closure_key=verified.closure_key,
            completed_at=evidence.completed_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        )
        return MonitorResult(
            MonitorState.VERIFIED, cid, state, f"sentinel:verified:{cid}",
            verification=verified, band_message=_draft(commitment, "VERIFIED", payload),
        )

    if state in (EvidenceState.FAILED, EvidenceState.INCONSISTENT):
        reason = state.value
    elif now < commitment.due_at:
        return MonitorResult(MonitorState.WAITING, cid, state)
    elif state is EvidenceState.UNAVAILABLE:
        reason = state.value
    elif commitment.reminder_count >= MAX_REMINDERS:
        reason = "reminder_limit_reached"
    else:
        number = commitment.reminder_count + 1
        return MonitorResult(MonitorState.REMINDER, cid, state, f"sentinel:reminder:{cid}:{number}", number)
    payload["reason"] = reason
    return MonitorResult(
        MonitorState.ESCALATED, cid, state, f"sentinel:escalate:{cid}",
        band_message=_draft(commitment, "ESCALATED", payload),
    )


def _matches(request: FollowupRequest, claim: FollowupClaim, now: datetime) -> bool:
    delivery = request.delivery
    commitment = claim.commitment
    ids = (commitment.action_id, commitment.reference, commitment.customer_id, commitment.subject_id,
           commitment.correlation_id, claim.fence)
    return (
        claim.reservation_id == request.reservation_id
        and (commitment.id, commitment.case_id, commitment.room_id)
        == (request.commitment_id, delivery.case_id, delivery.room_id)
        and all(isinstance(value, UUID) and value.int for value in ids)
        and (
            (commitment.kind is Action.REFUND and commitment.order_id is None)
            or (commitment.kind is Action.LOGISTICS_TICKET and isinstance(commitment.order_id, UUID)
                and bool(commitment.order_id.int))
        )
        and commitment.status == "pending"
        and all(isinstance(t, datetime) and t.utcoffset() is not None
                for t in (commitment.accepted_at, commitment.due_at, commitment.next_check_at))
        and commitment.accepted_at <= min(commitment.due_at, commitment.next_check_at)
        and commitment.next_check_at == request.scheduled_for <= now
        and type(commitment.reminder_count) is int and 0 <= commitment.reminder_count <= MAX_REMINDERS
    )


class Sentinel:
    def __init__(self, scope: SentinelScope, repository: MonitoringRepository):
        self._scope, self._repository = scope, repository

    async def handle(self, message: PlatformMessage, *, now: datetime) -> MonitorResult:
        request = parse_message(message, self._scope)
        if now.utcoffset() is None:
            raise ValueError("Monitoring requires an aware clock")
        try:
            if isinstance(request, MonitorRequest):
                identifier = await self._repository.register(request)
                if isinstance(identifier, UUID) and identifier.int:
                    return MonitorResult(MonitorState.REGISTERED, identifier)
                return MonitorResult(MonitorState.IGNORED)

            claim = await self._repository.claim_followup(request, now)
            if claim is None or not _matches(request, claim, now):
                return MonitorResult(MonitorState.IGNORED)
            try:
                evidence = await self._repository.load_completion(claim.commitment)
            except Exception:
                evidence = None
            result = _decide(claim.commitment, evidence, now)
            if await self._repository.finish(claim, result, now):
                return result
            return MonitorResult(MonitorState.IGNORED)
        except Exception:
            raise MonitoringUnavailable("Commitment transaction could not finish.") from None
