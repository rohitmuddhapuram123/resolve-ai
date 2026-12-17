"""Deterministic Atlas investigation and preparation of Nexus handoffs."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, TypeGuard
from uuid import UUID

from backend.band_handshake import MAX_CONTENT, Role, uuid_string
from backend.dispatch_identity import INVESTIGATE_CASE, dispatch_event_key, investigation_dispatch_id, parse_dispatch_id
from backend.memory import MemoryAdapter, RecallState


class IssueType(StrEnum):
    PAYMENT_MISMATCH = "payment_mismatch"
    DELAYED_DELIVERY = "delayed_delivery"


class Outcome(StrEnum):
    ACTIONABLE = "actionable"
    NO_ISSUE = "no_issue"
    INCOMPLETE = "incomplete_evidence"
    INCONSISTENT = "inconsistent_evidence"
    DUPLICATE = "duplicate"


class Priority(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"


class NextAction(StrEnum):
    CHECK_RECONCILIATION = "verify_payment_and_check_reconciliation_eligibility"
    CHECK_COURIER = "verify_courier_status_and_check_logistics_ticket_eligibility"
    REFRESH_EVIDENCE = "refresh_authoritative_evidence"
    NO_ACTION = "no_action"


class MemoryStatus(StrEnum):
    SKIPPED = "skipped"
    RECALLED = "recalled"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class InvestigationEvent:
    """IDs provided by an authenticated dispatcher from its persisted event."""

    event_key: str
    correlation_id: UUID
    issue_type: IssueType
    customer_id: UUID
    subject_id: UUID

    def __post_init__(self) -> None:
        ids = (self.correlation_id, self.customer_id, self.subject_id)
        if (
            not isinstance(self.event_key, str)
            or not 0 < len(self.event_key) <= 160
            or not self.event_key.isprintable()
            or not self.event_key.strip()
            or not isinstance(self.issue_type, IssueType)
            or any(not isinstance(identifier, UUID) or not identifier.int for identifier in ids)
        ):
            raise ValueError("Invalid investigation event")


@dataclass(frozen=True, slots=True)
class OrderEvidence:
    id: UUID
    customer_id: UUID


@dataclass(frozen=True, slots=True)
class PaymentEvidence:
    id: UUID
    customer_id: UUID
    order_id: UUID | None
    status: str | None
    # First authoritative capture observation. Payment created_at is insufficient.
    captured_since: datetime | None = None


@dataclass(frozen=True, slots=True)
class ShipmentEvidence:
    id: UUID
    order_id: UUID
    status: str | None
    expected_delivery: datetime | None
    actual_delivery: datetime | None


@dataclass(frozen=True, slots=True)
class Evidence:
    """Coherent snapshot with customer ID present only if its row exists."""

    customer_id: UUID | None
    order: OrderEvidence | None
    payment: PaymentEvidence | None = None
    shipment: ShipmentEvidence | None = None


class EvidenceRepository(Protocol):
    async def load_evidence(self, event: InvestigationEvent) -> Evidence | None:
        """Load the requested subject and its related rows from the database."""
        ...


@dataclass(frozen=True, slots=True)
class Finding:
    issue_type: IssueType
    outcome: Outcome
    evidence_summary: str
    next_action: NextAction
    priority: Priority | None = None


@dataclass(frozen=True, slots=True)
class CaseAssignment:
    id: UUID
    memory_enabled: bool


@dataclass(frozen=True, slots=True)
class NexusMessage:
    case_id: UUID
    correlation_id: UUID
    issue_type: IssueType
    priority: Priority
    evidence_summary: str
    next_action: NextAction
    dispatch_id: UUID

    def __post_init__(self) -> None:
        parse_dispatch_id(str(self.dispatch_id))

    @property
    def outbox_key(self) -> str:
        return dispatch_event_key(INVESTIGATE_CASE, self.dispatch_id)

    def encode(self) -> str:
        content = json.dumps({
            "message_type": INVESTIGATE_CASE,
            "dispatch_id": str(self.dispatch_id),
            "case_id": str(self.case_id),
            "correlation_id": str(self.correlation_id),
            "sender": Role.ATLAS,
            "recipient": Role.NEXUS,
            "payload": {
                "issue_type": self.issue_type,
                "priority": self.priority,
                "evidence_summary": self.evidence_summary,
                "proposed_next_action": self.next_action,
            },
        }, separators=(",", ":"))
        if len(content.encode("utf-8")) > MAX_CONTENT:
            raise ValueError("Investigation message exceeds the BAND transport limit")
        return content


@dataclass(frozen=True, slots=True)
class InvestigationResult:
    finding: Finding
    case_id: UUID | None = None
    memory_status: MemoryStatus = MemoryStatus.SKIPPED
    advisory_refs: tuple[str, ...] = ()
    nexus_message: NexusMessage | None = None


class InvestigationStore(Protocol):
    async def claim_event(self, event: InvestigationEvent) -> UUID | None:
        """Atomically lease by event key. Return None when already owned or handled."""
        ...

    async def get_or_create_case(
        self, event: InvestigationEvent, claim: UUID, finding: Finding,
    ) -> CaseAssignment:
        """Fence by lease and resolve the active case by subject and issue atomically."""
        ...

    async def finish_event(
        self, event: InvestigationEvent, claim: UUID, result: InvestigationResult,
    ) -> None:
        """Fence by lease and persist the outcome and optional outbox item atomically.

        Bind the handoff dispatch ID to event.event_key and reserve its outbox_key
        with the encoded envelope. Identical enqueue replays reuse the row.
        Conflicting content fails closed. Incomplete evidence can be rescheduled
        under the dispatcher's bounded retry policy. Failed leases must expire.
        """
        ...


_PAYMENT_NONCAPTURED = {"pending", "authorized", "failed", "cancelled", "refunded", "voided"}
_SHIPMENT_OPEN = {"pending", "processing", "shipped", "in_transit", "out_for_delivery", "delayed"}
_SHIPMENT_CLOSED = {"cancelled", "returned"}
_MEMORY_QUERIES = {
    IssueType.PAYMENT_MISMATCH: "What verification helped investigate a simulated captured payment without a matching order?",
    IssueType.DELAYED_DELIVERY: "What verification helped investigate a simulated overdue shipment without confirmed delivery?",
}


def _aware(value: datetime | None) -> TypeGuard[datetime]:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _payment(evidence: Evidence, event: InvestigationEvent, now: datetime, grace: timedelta) -> Finding:
    issue = event.issue_type
    payment, order = evidence.payment, evidence.order
    if payment is None:
        return Finding(issue, Outcome.INCOMPLETE, "Payment record is missing.", NextAction.REFRESH_EVIDENCE)
    if payment.id != event.subject_id or payment.customer_id != event.customer_id:
        return Finding(issue, Outcome.INCONSISTENT, "Payment identity or ownership does not match.", NextAction.REFRESH_EVIDENCE)
    if payment.order_id is not None and order is None:
        return Finding(issue, Outcome.INCOMPLETE, "The payment references an order that could not be read.", NextAction.REFRESH_EVIDENCE)
    if order is not None and (order.id != payment.order_id or order.customer_id != event.customer_id):
        return Finding(issue, Outcome.INCONSISTENT, "Payment and order relationships do not match.", NextAction.REFRESH_EVIDENCE)
    if payment.status in _PAYMENT_NONCAPTURED:
        return Finding(issue, Outcome.NO_ISSUE, "Payment is outside the captured-payment scenario.", NextAction.NO_ACTION)
    if payment.status != "captured":
        return Finding(issue, Outcome.INCOMPLETE, "Payment capture status is unconfirmed.", NextAction.REFRESH_EVIDENCE)
    if order is not None:
        return Finding(issue, Outcome.NO_ISSUE, "Captured payment has a matching order.", NextAction.NO_ACTION)
    if not _aware(payment.captured_since) or payment.captured_since > now:
        return Finding(issue, Outcome.INCOMPLETE, "A valid capture observation time is unavailable.", NextAction.REFRESH_EVIDENCE)
    if now - payment.captured_since < grace:
        return Finding(issue, Outcome.INCOMPLETE, "The payment capture grace period is still active.", NextAction.REFRESH_EVIDENCE)
    return Finding(
        issue, Outcome.ACTIONABLE, "Captured payment has no associated order after the grace period.",
        NextAction.CHECK_RECONCILIATION, Priority.HIGH,
    )


def _shipment(evidence: Evidence, event: InvestigationEvent, now: datetime) -> Finding:
    issue = event.issue_type
    shipment, order = evidence.shipment, evidence.order
    if shipment is None or order is None:
        return Finding(issue, Outcome.INCOMPLETE, "Shipment or associated order is missing.", NextAction.REFRESH_EVIDENCE)
    if shipment.id != event.subject_id or shipment.order_id != order.id or order.customer_id != event.customer_id:
        return Finding(issue, Outcome.INCONSISTENT, "Shipment and order relationships do not match.", NextAction.REFRESH_EVIDENCE)
    if shipment.actual_delivery is not None:
        if not _aware(shipment.actual_delivery) or shipment.actual_delivery > now or shipment.status != "delivered":
            return Finding(issue, Outcome.INCONSISTENT, "Delivery timestamp and status do not confirm delivery.", NextAction.REFRESH_EVIDENCE)
        return Finding(issue, Outcome.NO_ISSUE, "Delivery is confirmed by status and timestamp.", NextAction.NO_ACTION)
    if shipment.status in _SHIPMENT_CLOSED:
        return Finding(issue, Outcome.NO_ISSUE, "Shipment is outside the active delivery scenario.", NextAction.NO_ACTION)
    if shipment.status not in _SHIPMENT_OPEN or not _aware(shipment.expected_delivery):
        return Finding(issue, Outcome.INCOMPLETE, "Shipment status or delivery timing is unconfirmed.", NextAction.REFRESH_EVIDENCE)
    if shipment.expected_delivery >= now:
        return Finding(issue, Outcome.NO_ISSUE, "The shipment deadline has not passed.", NextAction.NO_ACTION)
    return Finding(
        issue, Outcome.ACTIONABLE, "The shipment deadline passed without confirmed delivery.",
        NextAction.CHECK_COURIER, Priority.MEDIUM,
    )


def evaluate(event: InvestigationEvent, evidence: Evidence | None, now: datetime, payment_grace: timedelta) -> Finding:
    """Evaluate current authoritative evidence without calling memory or transport."""
    if not _aware(now) or payment_grace <= timedelta(0):
        raise ValueError("Investigation requires an aware clock and a positive payment grace period")
    if evidence is None or evidence.customer_id is None:
        return Finding(event.issue_type, Outcome.INCOMPLETE, "Customer evidence is missing.", NextAction.REFRESH_EVIDENCE)
    if evidence.customer_id != event.customer_id:
        return Finding(event.issue_type, Outcome.INCONSISTENT, "Customer evidence does not match the event.", NextAction.REFRESH_EVIDENCE)
    if event.issue_type is IssueType.PAYMENT_MISMATCH:
        return _payment(evidence, event, now, payment_grace)
    return _shipment(evidence, event, now)


class InvestigationUnavailable(Exception):
    """An authoritative repository step could not finish."""


class AtlasInvestigator:
    def __init__(
        self, evidence: EvidenceRepository, store: InvestigationStore, *,
        payment_grace: timedelta, memory: MemoryAdapter | None = None,
    ) -> None:
        if payment_grace <= timedelta(0):
            raise ValueError("Payment grace period must be positive")
        self._evidence = evidence
        self._store = store
        self._payment_grace = payment_grace
        self._memory = memory

    async def investigate(self, event: InvestigationEvent, *, now: datetime) -> InvestigationResult:
        if not _aware(now):
            raise ValueError("Investigation requires an aware clock")
        try:
            claim = await self._store.claim_event(event)
            if claim is None:
                return InvestigationResult(Finding(
                    event.issue_type, Outcome.DUPLICATE, "Event already claimed or handled.", NextAction.NO_ACTION,
                ))
            evidence = await self._evidence.load_evidence(event)
            finding = evaluate(event, evidence, now, self._payment_grace)
            result = InvestigationResult(finding)
            if finding.outcome is Outcome.ACTIONABLE and finding.priority is not None:
                case = await self._store.get_or_create_case(event, claim, finding)
                if not isinstance(case.id, UUID) or not case.id.int or type(case.memory_enabled) is not bool:
                    raise ValueError("Invalid case assignment")
                message = NexusMessage(
                    case.id, event.correlation_id, event.issue_type, finding.priority,
                    finding.evidence_summary, finding.next_action, investigation_dispatch_id(event.event_key),
                )
                memory_status, refs = await self._recall(event.issue_type, case.memory_enabled)
                result = InvestigationResult(finding, case.id, memory_status, refs, message)
            await self._store.finish_event(event, claim, result)
        except Exception:
            raise InvestigationUnavailable("Investigation repository could not finish.") from None
        return result

    async def _recall(self, issue: IssueType, enabled: bool) -> tuple[MemoryStatus, tuple[str, ...]]:
        if not enabled:
            return MemoryStatus.SKIPPED, ()
        if self._memory is None:
            return MemoryStatus.UNAVAILABLE, ()
        try:
            async with asyncio.timeout(8):
                recalled = await self._memory.recall(_MEMORY_QUERIES[issue])
            if recalled.state is RecallState.DISABLED:
                return MemoryStatus.SKIPPED, ()
            if recalled.state is RecallState.SUCCEEDED:
                # Preserve only UUID fact references. Recalled text never enters findings or messages.
                refs = (uuid_string(memory.memory_id) for memory in recalled.memories[:5])
                return MemoryStatus.RECALLED, tuple(dict.fromkeys(ref for ref in refs if ref is not None))
        except Exception:
            return MemoryStatus.UNAVAILABLE, ()
        return MemoryStatus.UNAVAILABLE, ()
