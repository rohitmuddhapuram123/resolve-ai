"""Deterministic authorization rules for Nexus's simulated business actions."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from enum import StrEnum
from typing import ClassVar
from uuid import UUID

from backend.atlas import Evidence, InvestigationEvent, IssueType, Outcome, evaluate


class Action(StrEnum):
    REFUND = "simulated_refund"
    LOGISTICS_TICKET = "simulated_logistics_ticket"


class RefundDisposition(StrEnum):
    # A trusted policy decision covering both refund authorization and
    # reconciliation eligibility. No decision means escalation.
    REFUND_AUTHORIZED = "refund_authorized"
    RECONCILE = "reconcile"
    DENIED = "denied"


class PolicyStop(StrEnum):
    MISSING_EVIDENCE = "missing_evidence"
    INCONSISTENT_EVIDENCE = "inconsistent_evidence"
    NO_ACTIVE_ISSUE = "no_active_issue"
    CASE_NOT_ELIGIBLE = "case_not_eligible"
    SIMULATION_NOT_AUTHORIZED = "simulation_not_authorized"
    REFUND_ALREADY_STARTED = "refund_already_started"
    UNCONFIRMED_REFUND_STATE = "unconfirmed_refund_state"
    INVALID_AMOUNT_OR_CURRENCY = "invalid_amount_or_currency"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    REFUND_DENIED = "refund_denied"
    REFUND_POLICY_UNSPECIFIED = "refund_policy_unspecified"
    FOLLOWUP_UNSPECIFIED = "followup_unspecified"


@dataclass(frozen=True, slots=True)
class PaymentTerms:
    amount: Decimal | None
    currency: str | None
    refund_status: str | None
    has_refund_reference: bool
    disposition: RefundDisposition | None = None


@dataclass(frozen=True, slots=True)
class ResolutionContext:
    """A fresh snapshot tied to a case and its persisted Atlas dispatch."""

    case_id: UUID
    room_id: UUID
    event: InvestigationEvent
    case_status: str
    case_order_id: UUID | None
    case_payment_id: UUID | None
    evidence: Evidence | None
    simulation_authorized: bool
    followup_due_at: datetime | None
    payment_terms: PaymentTerms | None = None


@dataclass(frozen=True, slots=True)
class RefundPlan:
    kind: ClassVar[Action] = Action.REFUND
    payment_id: UUID
    amount: Decimal
    currency: str
    followup_due_at: datetime

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.payment_id}"


@dataclass(frozen=True, slots=True)
class LogisticsPlan:
    kind: ClassVar[Action] = Action.LOGISTICS_TICKET
    shipment_id: UUID
    order_id: UUID
    followup_due_at: datetime

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.shipment_id}"


ActionPlan = RefundPlan | LogisticsPlan


def decide(context: ResolutionContext, *, now: datetime, payment_grace: timedelta) -> ActionPlan | PolicyStop:
    event, evidence = context.event, context.evidence
    if context.case_status not in ("detected", "investigating"):
        return PolicyStop.CASE_NOT_ELIGIBLE
    finding = evaluate(event, evidence, now, payment_grace)
    if finding.outcome is Outcome.INCONSISTENT:
        return PolicyStop.INCONSISTENT_EVIDENCE
    if finding.outcome is Outcome.INCOMPLETE or evidence is None:
        return PolicyStop.MISSING_EVIDENCE

    if event.issue_type is IssueType.PAYMENT_MISMATCH:
        payment = evidence.payment
        if (
            payment is None or context.case_payment_id != event.subject_id
            or context.case_order_id not in (None, payment.order_id)
        ):
            return PolicyStop.INCONSISTENT_EVIDENCE
    else:
        order = evidence.order
        if order is None or context.case_order_id != order.id:
            return PolicyStop.INCONSISTENT_EVIDENCE
        if context.case_payment_id is not None:
            linked_payment = evidence.payment
            if linked_payment is None:
                return PolicyStop.MISSING_EVIDENCE
            if (
                linked_payment.id != context.case_payment_id or linked_payment.order_id != order.id
                or linked_payment.customer_id != event.customer_id
            ):
                return PolicyStop.INCONSISTENT_EVIDENCE

    if finding.outcome is not Outcome.ACTIONABLE:
        return PolicyStop.NO_ACTIVE_ISSUE
    if context.simulation_authorized is not True:
        return PolicyStop.SIMULATION_NOT_AUTHORIZED
    due_at = context.followup_due_at
    if due_at is None or due_at.utcoffset() is None or due_at <= now:
        return PolicyStop.FOLLOWUP_UNSPECIFIED

    if event.issue_type is IssueType.DELAYED_DELIVERY:
        return LogisticsPlan(event.subject_id, order.id, due_at)
    return _refund(context.payment_terms, event.subject_id, due_at)


def _refund(terms: PaymentTerms | None, payment_id: UUID, due_at: datetime) -> RefundPlan | PolicyStop:
    if terms is None:
        return PolicyStop.MISSING_EVIDENCE
    if terms.refund_status in {"pending", "processing", "settled", "refunded", "succeeded", "completed"}:
        return PolicyStop.REFUND_ALREADY_STARTED
    if terms.refund_status != "none" or terms.has_refund_reference is not False:
        return PolicyStop.UNCONFIRMED_REFUND_STATE

    amount = terms.amount
    # The bound comes from payments.amount numeric(12,2), not a refund policy limit.
    if (
        not isinstance(amount, Decimal) or not amount.is_finite()
        or not 0 < amount < Decimal("10000000000") or terms.currency != "INR"
    ):
        return PolicyStop.INVALID_AMOUNT_OR_CURRENCY
    with localcontext(prec=28):
        money = amount.quantize(Decimal("0.01"))
    if money != amount:
        return PolicyStop.INVALID_AMOUNT_OR_CURRENCY

    if terms.disposition is RefundDisposition.RECONCILE:
        return PolicyStop.RECONCILIATION_REQUIRED
    if terms.disposition is RefundDisposition.DENIED:
        return PolicyStop.REFUND_DENIED
    if terms.disposition is not RefundDisposition.REFUND_AUTHORIZED:
        return PolicyStop.REFUND_POLICY_UNSPECIFIED
    return RefundPlan(payment_id, money, terms.currency, due_at)
