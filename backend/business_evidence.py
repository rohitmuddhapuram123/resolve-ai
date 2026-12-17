"""Authoritative synthetic evidence and projections for the business agents."""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from enum import StrEnum
from uuid import UUID

from backend.atlas import Evidence, InvestigationEvent, IssueType, OrderEvidence, PaymentEvidence, ShipmentEvidence
from backend.business_policy import Action, PaymentTerms, RefundDisposition
from backend.database import Database
from backend.sentinel import Commitment, CompletionEvidence


class EvidenceInvalid(ValueError):
    """The authoritative data did not match the subject or evidence contract."""


class EvidenceKind(StrEnum):
    PAYMENT_CAPTURED = "PAYMENT_CAPTURED"
    REFUND_AUTHORIZED = "REFUND_AUTHORIZED"
    REFUND_SETTLED = "REFUND_SETTLED"
    DELIVERY_CONFIRMED = "DELIVERY_CONFIRMED"


def _id(value: object) -> UUID:
    if isinstance(value, UUID) and value.int:
        return value
    if isinstance(value, str) and len(value) == 36:
        try:
            identifier = UUID(value)
        except ValueError:
            raise EvidenceInvalid("Invalid evidence UUID") from None
        if identifier.int and str(identifier) == value:
            return identifier
    raise EvidenceInvalid("Invalid evidence UUID")


def _optional_id(value: object) -> UUID | None:
    return None if value is None else _id(value)


def _instant(value: object) -> datetime:
    if isinstance(value, str) and len(value) <= 40 and "T" in value:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise EvidenceInvalid("Invalid evidence timestamp") from None
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value
    raise EvidenceInvalid("Invalid evidence timestamp")


def _amount(value: object) -> Decimal:
    if isinstance(value, int) and not isinstance(value, bool):
        value = Decimal(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value):
        value = Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite() or not 0 < value < Decimal("10000000000"):
        raise EvidenceInvalid("Invalid evidence amount")
    with localcontext(prec=28):
        rounded = value.quantize(Decimal("0.01"))
    if rounded != value:
        raise EvidenceInvalid("Invalid evidence precision")
    return rounded


@dataclass(frozen=True, slots=True)
class EvidenceFact:
    id: UUID
    kind: EvidenceKind
    customer_id: UUID
    subject_id: UUID
    occurred_at: datetime
    synthetic: bool
    order_id: UUID | None = None
    amount: Decimal | None = None
    currency: str | None = None
    action_id: UUID | None = None
    reference: UUID | None = None

    def __post_init__(self) -> None:
        if self.synthetic is not True or not isinstance(self.kind, EvidenceKind):
            raise EvidenceInvalid("Evidence must be an approved synthetic kind")
        for identifier in (self.id, self.customer_id, self.subject_id):
            if not isinstance(identifier, UUID):
                raise EvidenceInvalid("Invalid evidence UUID")
            _id(identifier)
        for identifier in (self.order_id, self.action_id, self.reference):
            if identifier is not None and (not isinstance(identifier, UUID) or not identifier.int):
                raise EvidenceInvalid("Invalid evidence UUID")
        if not isinstance(self.occurred_at, datetime):
            raise EvidenceInvalid("Invalid evidence timestamp")
        _instant(self.occurred_at)
        if self.kind is EvidenceKind.DELIVERY_CONFIRMED:
            if self.order_id is None or self.amount is not None or self.currency is not None:
                raise EvidenceInvalid("Invalid delivery evidence fields")
        else:
            if self.kind is not EvidenceKind.PAYMENT_CAPTURED and self.order_id is not None:
                raise EvidenceInvalid("Refund evidence requires an unlinked payment")
            if not isinstance(self.amount, Decimal) or not isinstance(self.currency, str):
                raise EvidenceInvalid("Payment evidence requires exact money")
            _amount(self.amount)
            if not re.fullmatch(r"[A-Z]{3}", self.currency):
                raise EvidenceInvalid("Invalid evidence currency")
        if self.kind in (EvidenceKind.REFUND_SETTLED, EvidenceKind.DELIVERY_CONFIRMED):
            if self.action_id is None or self.reference is None:
                raise EvidenceInvalid("Completion evidence requires an accepted action and reference")
        elif self.action_id is not None or self.reference is not None:
            raise EvidenceInvalid("Unexpected evidence action fields")

    @classmethod
    def from_row(cls, row: object) -> "EvidenceFact":
        if not isinstance(row, dict) or row.keys() != cls.__dataclass_fields__.keys():
            raise EvidenceInvalid("Invalid evidence row")
        try:
            return cls(
                _id(row["id"]), EvidenceKind(row["kind"]), _id(row["customer_id"]), _id(row["subject_id"]),
                _instant(row["occurred_at"]), row["synthetic"], _optional_id(row["order_id"]),
                _amount(row["amount"]) if row["amount"] is not None else None,
                row["currency"], _optional_id(row["action_id"]), _optional_id(row["reference"]),
            )
        except (ValueError, TypeError):
            raise EvidenceInvalid("Invalid evidence row") from None

    def as_record(self) -> dict:
        return {
            "id": str(self.id), "kind": self.kind.value, "customer_id": str(self.customer_id),
            "subject_id": str(self.subject_id), "occurred_at": self.occurred_at.isoformat(),
            "synthetic": self.synthetic, "order_id": str(self.order_id) if self.order_id else None,
            "amount": format(_amount(self.amount), "f") if self.amount is not None else None,
            "currency": self.currency, "action_id": str(self.action_id) if self.action_id else None,
            "reference": str(self.reference) if self.reference else None,
        }


@dataclass(frozen=True, slots=True)
class PaymentSnapshot:
    evidence: Evidence
    terms: PaymentTerms


def _binding(fact: EvidenceFact, kind: EvidenceKind, event: InvestigationEvent, order_id: UUID | None) -> None:
    if (fact.kind, fact.customer_id, fact.subject_id, fact.order_id) != (
        kind, event.customer_id, event.subject_id, order_id,
    ):
        raise EvidenceInvalid("Evidence ownership or subject mismatch")


def _order(row: object, order_id: UUID | None, customer_id: UUID) -> OrderEvidence | None:
    if row is None and order_id is None:
        return None
    if not isinstance(row, dict) or _id(row.get("id")) != order_id or _id(row.get("customer_id")) != customer_id:
        raise EvidenceInvalid("Order ownership or subject mismatch")
    return OrderEvidence(_id(row["id"]), customer_id)


def _text(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise EvidenceInvalid("Invalid commerce state")


class BusinessEvidenceRepository:
    def __init__(self, database: Database):
        self._db = database

    async def record(self, fact: EvidenceFact) -> UUID:
        identifier = _id(await self._db.record_business_evidence(fact.as_record()))
        if identifier != fact.id:
            raise EvidenceInvalid("Evidence write returned an unexpected UUID")
        return identifier

    async def load_payment_snapshot(self, event: InvestigationEvent) -> PaymentSnapshot | None:
        if event.issue_type is not IssueType.PAYMENT_MISMATCH:
            raise EvidenceInvalid("Payment snapshot requires a payment event")
        row = await self._db.read_business_subject(event.customer_id, payment_id=event.subject_id)
        if row is None:
            return None
        payment = row.get("payment")
        if not isinstance(payment, dict) or (_id(payment.get("id")), _id(payment.get("customer_id"))) != (
            event.subject_id, event.customer_id,
        ):
            raise EvidenceInvalid("Payment ownership or subject mismatch")
        order_id = _optional_id(payment.get("order_id"))
        order = _order(row.get("order"), order_id, event.customer_id)
        amount = _amount(payment.get("amount"))
        read_at = _instant(row.get("read_at"))
        capture = EvidenceFact.from_row(row["capture"]) if row.get("capture") is not None else None
        authorization = EvidenceFact.from_row(row["authorization"]) if row.get("authorization") is not None else None
        if capture is not None:
            _binding(capture, EvidenceKind.PAYMENT_CAPTURED, event, order_id)
            if capture.amount != amount or capture.occurred_at > read_at:
                raise EvidenceInvalid("Capture amount or observation does not match payment")
        disposition = None
        if authorization is not None:
            _binding(authorization, EvidenceKind.REFUND_AUTHORIZED, event, order_id)
            if (capture is None or not capture.occurred_at <= authorization.occurred_at <= read_at
                or (authorization.amount, authorization.currency) != (amount, capture.currency)):
                raise EvidenceInvalid("Refund authorization does not match capture")
            disposition = RefundDisposition.REFUND_AUTHORIZED
        status = _text(payment.get("status"))
        has_reference = payment.get("has_refund_reference")
        if not isinstance(has_reference, bool):
            raise EvidenceInvalid("Refund reference state is missing")
        terms = PaymentTerms(
            amount, capture.currency if capture else None, _text(payment.get("refund_status")),
            has_reference, disposition,
        )
        return PaymentSnapshot(
            Evidence(event.customer_id, order, payment=PaymentEvidence(
                event.subject_id, event.customer_id, order_id, status, capture.occurred_at if capture else None,
            )),
            terms,
        )

    async def load_evidence(self, event: InvestigationEvent) -> Evidence | None:
        if event.issue_type is IssueType.PAYMENT_MISMATCH:
            snapshot = await self.load_payment_snapshot(event)
            return snapshot.evidence if snapshot else None
        row = await self._db.read_business_subject(event.customer_id, shipment_id=event.subject_id)
        if row is None:
            return None
        shipment = row.get("shipment")
        if not isinstance(shipment, dict) or _id(shipment.get("id")) != event.subject_id:
            raise EvidenceInvalid("Shipment subject mismatch")
        order_id = _id(shipment.get("order_id"))
        order = _order(row.get("order"), order_id, event.customer_id)
        due, completed = shipment.get("expected_delivery"), shipment.get("actual_delivery")
        return Evidence(event.customer_id, order, shipment=ShipmentEvidence(
            event.subject_id, order_id, _text(shipment.get("status")),
            _instant(due) if due is not None else None, _instant(completed) if completed is not None else None,
        ))

    async def load_completion(self, commitment: Commitment) -> CompletionEvidence | None:
        row = await self._db.read_business_completion(commitment.action_id)
        if row is None:
            return None
        if row.get("status") == "pending":
            if row.keys() != {"status", "action_id", "reference", "customer_id", "subject_id", "order_id"}:
                raise EvidenceInvalid("Invalid pending refund snapshot")
            action, reference, customer, subject = (
                _id(row[key]) for key in ("action_id", "reference", "customer_id", "subject_id")
            )
            if (commitment.kind is not Action.REFUND or row["order_id"] is not None
                or commitment.order_id is not None or (action, reference, customer, subject) != (
                    commitment.action_id, commitment.reference, commitment.customer_id, commitment.subject_id,
                )):
                raise EvidenceInvalid("Pending refund does not match the commitment")
            return CompletionEvidence(action, action, reference, customer, subject, None, "pending")
        proof = EvidenceFact.from_row(row)
        if commitment.kind is Action.REFUND:
            kind, status = EvidenceKind.REFUND_SETTLED, "settled"
        elif commitment.kind is Action.LOGISTICS_TICKET:
            kind, status = EvidenceKind.DELIVERY_CONFIRMED, "delivered"
        else:
            raise EvidenceInvalid("Unsupported commitment action")
        if (proof.kind, proof.action_id, proof.reference, proof.customer_id, proof.subject_id, proof.order_id) != (
            kind, commitment.action_id, commitment.reference, commitment.customer_id,
            commitment.subject_id, commitment.order_id,
        ) or proof.occurred_at < _instant(commitment.accepted_at):
            raise EvidenceInvalid("Completion evidence does not match the commitment")
        return CompletionEvidence(
            proof.id, commitment.action_id, commitment.reference, proof.customer_id, proof.subject_id,
            proof.order_id, status, proof.occurred_at,
        )
