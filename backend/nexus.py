"""Nexus BAND admission, resolution orchestration and outbound message drafts."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from band.core import PlatformMessage

from backend.atlas import IssueType, NextAction, Priority
from backend.band_handshake import LEADING_MENTION, MAX_CONTENT, Role, unique_object, uuid_string
from backend.business_policy import (
    Action, ActionPlan, LogisticsPlan, PolicyStop, RefundPlan, ResolutionContext, decide,
)
from backend.dispatch_identity import (
    INVESTIGATE_CASE, RESOLUTION_RESULT, dispatch_event_key, investigation_dispatch_id,
    parse_dispatch_id, resolution_dispatch_id,
)


class InvalidHandoff(ValueError):
    """Untrusted or unbound BAND handoff. The worker should give no room reply."""


class ResolutionUnavailable(Exception):
    """A repository operation failed. Do not resend a reserved action."""


@dataclass(frozen=True, slots=True)
class NexusScope:
    room_id: UUID
    atlas_id: UUID
    nexus_id: UUID

    def __post_init__(self) -> None:
        ids = (self.room_id, self.atlas_id, self.nexus_id)
        if any(not isinstance(value, UUID) or not value.int for value in ids) or len(set(ids)) != 3:
            raise ValueError("Invalid Nexus BAND scope")


@dataclass(frozen=True, slots=True)
class InvestigationRequest:
    transport_id: UUID
    case_id: UUID
    correlation_id: UUID
    issue_type: IssueType
    dispatch_id: UUID


def parse_handoff(message: PlatformMessage, scope: NexusScope) -> InvestigationRequest:
    """Bind the documented envelope to authenticated BAND metadata."""
    transport_id = uuid_string(message.id)
    metadata = message.metadata
    mentions = metadata.get("mentions") if isinstance(metadata, dict) else None
    if (
        transport_id is None or message.message_type != "text"
        or uuid_string(message.room_id) != str(scope.room_id)
        or message.sender_type != "Agent" or uuid_string(message.sender_id) != str(scope.atlas_id)
        or not isinstance(mentions, list) or len(mentions) != 1
        or not isinstance(mentions[0], dict)
        or uuid_string(mentions[0].get("id")) != str(scope.nexus_id)
        or mentions[0].get("kind") not in (None, "mention")
    ):
        raise InvalidHandoff("Untrusted BAND metadata")

    content = message.content
    if not isinstance(content, str) or len(content) > MAX_CONTENT:
        raise InvalidHandoff("Invalid investigation envelope")
    try:
        if len(content.encode("utf-8")) > MAX_CONTENT:
            raise ValueError
        body = json.loads(LEADING_MENTION.sub("", content, count=1), object_pairs_hook=unique_object)
        if not isinstance(body, dict) or body.keys() != {
            "message_type", "case_id", "correlation_id", "sender", "recipient", "payload", "dispatch_id",
        }:
            raise ValueError
        if (body["message_type"], body["sender"], body["recipient"]) != (
            INVESTIGATE_CASE, Role.ATLAS, Role.NEXUS,
        ):
            raise ValueError
        case_id = uuid_string(body["case_id"])
        correlation_id = uuid_string(body["correlation_id"])
        dispatch_id = parse_dispatch_id(body["dispatch_id"])
        payload = body["payload"]
        if case_id is None or correlation_id is None or not isinstance(payload, dict) or payload.keys() != {
            "issue_type", "priority", "evidence_summary", "proposed_next_action",
        }:
            raise ValueError
        issue = IssueType(payload["issue_type"])
        Priority(payload["priority"])
        NextAction(payload["proposed_next_action"])
        summary = payload["evidence_summary"]
        if not isinstance(summary, str) or not summary.strip() or not summary.isprintable():
            raise ValueError
    except (ValueError, RecursionError):
        raise InvalidHandoff("Invalid investigation envelope") from None
    # Keep only routing data. The incoming summary and proposed action never enter policy.
    return InvestigationRequest(UUID(transport_id), UUID(case_id), UUID(correlation_id), issue, dispatch_id)


class ReservationStop(StrEnum):
    DUPLICATE = "duplicate"
    STALE = "stale_evidence"


@dataclass(frozen=True, slots=True)
class Reservation:
    action_id: UUID
    key: str
    fence: UUID = field(repr=False)


class ReceiptState(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class ActionReceipt:
    action_id: UUID
    state: ReceiptState
    reference: UUID | None = None


class ResolutionState(StrEnum):
    DUPLICATE = "duplicate"
    DENIED = "denied"
    ESCALATED = "escalated"
    AWAITING_VERIFICATION = "awaiting_verification"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class Outbound:
    message_type: str
    case_id: UUID
    correlation_id: UUID
    recipient: str
    payload: dict[str, str]
    dispatch_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.message_type == RESOLUTION_RESULT:
            parse_dispatch_id(str(self.dispatch_id))
        elif self.dispatch_id is not None:
            raise ValueError("Unexpected BAND dispatch ID")

    @property
    def outbox_key(self) -> str | None:
        if self.dispatch_id is None:
            return None
        return dispatch_event_key(self.message_type, self.dispatch_id)

    def encode(self) -> str:
        body = {
            "message_type": self.message_type, "case_id": str(self.case_id),
            "correlation_id": str(self.correlation_id), "sender": Role.NEXUS,
            "recipient": self.recipient, "payload": self.payload,
        }
        if self.dispatch_id is not None:
            body["dispatch_id"] = str(self.dispatch_id)
        content = json.dumps(body, separators=(",", ":"))
        if len(content.encode("utf-8")) > MAX_CONTENT:
            raise ValueError("Resolution message exceeds the BAND transport limit")
        return content


@dataclass(frozen=True, slots=True)
class ResolutionResult:
    state: ResolutionState
    reason: str
    messages: tuple[Outbound, ...] = ()
    receipt: ActionReceipt | None = None


class ResolutionRepository(Protocol):
    async def claim_delivery(self, request: InvestigationRequest) -> bool:
        """Atomically admit a transport message once, with bounded recovery of unfinished deliveries."""
        ...

    async def load_context(self, request: InvestigationRequest) -> ResolutionContext | None:
        """Read the Atlas dispatch bound to the trusted transport receipt and its source event.

        Bind by request.transport_id and verify the persisted wire identity against
        request.dispatch_id. If the receipt is still being recorded, leave the
        delivery recoverable. Read the case, records and policy in the same snapshot.
        """
        ...

    async def reserve_action(
        self, request: InvestigationRequest, context: ResolutionContext, plan: ActionPlan,
    ) -> Reservation | ReservationStop:
        """Recheck policy inputs under lock and reserve the globally unique plan.key.

        Only a new reservation may dispatch. An unfinished reservation requires
        reconciliation rather than granting another dispatch when a lease expires.
        """
        ...

    async def finish_delivery(
        self, request: InvestigationRequest, result: ResolutionResult, reservation: Reservation | None = None,
    ) -> None:
        """Atomically persist the fenced result, delivery state and outbound drafts.

        Bind the result dispatch ID to request.transport_id and reserve its
        outbox_key with the encoded envelope. Identical enqueue replays reuse the
        row. Conflicting content fails closed.

        Accepted actions may advance to awaiting_verification. Case closure
        requires independent authoritative evidence and is outside this interface.
        """
        ...


class SimulatedBusinessTools(Protocol):
    async def simulate_refund(self, plan: RefundPlan, reservation: Reservation) -> ActionReceipt:
        """Apply once in the simulator under the durable key/fence and recheck eligibility at mutation."""
        ...

    async def open_logistics_ticket(self, plan: LogisticsPlan, reservation: Reservation) -> ActionReceipt:
        """Apply once in the simulator under the durable key/fence and recheck eligibility at mutation."""
        ...


_ESCALATE = {
    PolicyStop.MISSING_EVIDENCE, PolicyStop.INCONSISTENT_EVIDENCE, PolicyStop.UNCONFIRMED_REFUND_STATE,
    PolicyStop.REFUND_POLICY_UNSPECIFIED, PolicyStop.FOLLOWUP_UNSPECIFIED, PolicyStop.RECONCILIATION_REQUIRED,
}
_RECEIPT_RESULTS = {
    ReceiptState.ACCEPTED: (ResolutionState.AWAITING_VERIFICATION, "simulated_action_accepted"),
    ReceiptState.REJECTED: (ResolutionState.ESCALATED, "simulated_action_rejected"),
    ReceiptState.UNCERTAIN: (ResolutionState.UNCERTAIN, "reconcile_before_retry"),
}
_RESULT_SPECS = {
    reason.value: (ResolutionState.ESCALATED if reason in _ESCALATE else ResolutionState.DENIED, False)
    for reason in PolicyStop
}
_RESULT_SPECS[ReservationStop.STALE.value] = (ResolutionState.ESCALATED, False)
_RESULT_SPECS.update({reason: (state, True) for state, reason in _RECEIPT_RESULTS.values()})


def resolution_result_spec(reason: str) -> tuple[ResolutionState, bool]:
    """Return the wire status and whether both action fields are required."""
    try:
        return _RESULT_SPECS[reason]
    except KeyError:
        raise ValueError("Unknown resolution result reason") from None


def _result(
    request: InvestigationRequest, reason: str, *,
    plan: ActionPlan | None = None, receipt: ActionReceipt | None = None,
) -> ResolutionResult:
    state, requires_action = resolution_result_spec(reason)
    if (plan is not None) != requires_action or (receipt is not None) != requires_action:
        raise ValueError("Invalid resolution action fields")
    payload = {"status": state.value, "reason": reason}
    if plan is not None and receipt is not None:
        payload.update(action_type=plan.kind.value, action_id=str(receipt.action_id))
    resolution = Outbound(
        RESOLUTION_RESULT, request.case_id, request.correlation_id, Role.ATLAS, payload,
        resolution_dispatch_id(request.transport_id),
    )
    if state is not ResolutionState.AWAITING_VERIFICATION or plan is None or receipt is None:
        return ResolutionResult(state, reason, (resolution,), receipt)

    due_at = plan.followup_due_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    promised = "verify_refund_settlement" if plan.kind is Action.REFUND else "verify_delivery"
    commitment = Outbound("MONITOR_COMMITMENT", request.case_id, request.correlation_id, "sentinel", {
        "action_id": str(receipt.action_id), "reference": str(receipt.reference),
        "action_type": plan.kind.value, "promised_action": promised, "responsible_party": "sentinel",
        "due_at": due_at, "next_check_at": due_at, "status": "pending",
    })
    return ResolutionResult(state, reason, (resolution, commitment), receipt)


def _valid_id(value: object) -> bool:
    return isinstance(value, UUID) and bool(value.int)


class NexusResolver:
    def __init__(
        self, scope: NexusScope, repository: ResolutionRepository, tools: SimulatedBusinessTools, *,
        payment_grace: timedelta,
    ) -> None:
        if payment_grace <= timedelta(0):
            raise ValueError("Payment grace period must be positive")
        self._scope, self._repository, self._tools = scope, repository, tools
        self._payment_grace = payment_grace

    async def handle(self, message: PlatformMessage, *, now: datetime) -> ResolutionResult:
        request = parse_handoff(message, self._scope)
        if now.utcoffset() is None:
            raise ValueError("Resolution requires an aware clock")
        try:
            if not await self._repository.claim_delivery(request):
                return ResolutionResult(ResolutionState.DUPLICATE, "transport_message_already_claimed")
            context = await self._repository.load_context(request)
            if (
                context is None or context.case_id != request.case_id or context.room_id != self._scope.room_id
                or context.event.correlation_id != request.correlation_id or context.event.issue_type is not request.issue_type
                or investigation_dispatch_id(context.event.event_key) != request.dispatch_id
            ):
                raise InvalidHandoff("Investigation does not match a persisted Atlas dispatch")
            return await self._resolve(request, context, now)
        except InvalidHandoff:
            raise
        except Exception:
            raise ResolutionUnavailable("Resolution repository could not finish.") from None

    async def _resolve(
        self, request: InvestigationRequest, context: ResolutionContext, now: datetime,
    ) -> ResolutionResult:
        plan = decide(context, now=now, payment_grace=self._payment_grace)
        reservation = None
        if isinstance(plan, PolicyStop):
            result = _result(request, plan.value)
        else:
            reserved = await self._repository.reserve_action(request, context, plan)
            if reserved is ReservationStop.DUPLICATE:
                result = ResolutionResult(ResolutionState.DUPLICATE, "business_action_already_reserved")
            elif reserved is ReservationStop.STALE:
                result = _result(request, reserved.value)
            else:
                if (
                    not isinstance(reserved, Reservation) or reserved.key != plan.key
                    or not _valid_id(reserved.action_id) or not _valid_id(reserved.fence)
                ):
                    raise ValueError("Invalid action reservation")
                reservation = reserved
                receipt = await self._execute(plan, reservation)
                _, reason = _RECEIPT_RESULTS[receipt.state]
                result = _result(request, reason, plan=plan, receipt=receipt)
        await self._repository.finish_delivery(request, result, reservation)
        return result

    async def _execute(self, plan: ActionPlan, reservation: Reservation) -> ActionReceipt:
        try:
            async with asyncio.timeout(8):
                if isinstance(plan, RefundPlan):
                    receipt = await self._tools.simulate_refund(plan, reservation)
                else:
                    receipt = await self._tools.open_logistics_ticket(plan, reservation)
        except Exception:
            return ActionReceipt(reservation.action_id, ReceiptState.UNCERTAIN)
        if isinstance(receipt, ActionReceipt) and receipt.action_id == reservation.action_id:
            if receipt.state is ReceiptState.ACCEPTED and _valid_id(receipt.reference):
                return receipt
            if receipt.state is ReceiptState.REJECTED and receipt.reference is None:
                return receipt
        return ActionReceipt(reservation.action_id, ReceiptState.UNCERTAIN)
