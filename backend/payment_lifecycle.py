"""BAND admission and outcome-memory adapters for the simulated refund lifecycle."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from band.core import PlatformMessage

from backend.band_dispatcher import validate_business_envelope
from backend.band_handshake import LEADING_MENTION, MAX_CONTENT, uuid4_string, uuid_string
from backend.business_persistence import BusinessDispatchScope, _uuid
from backend.database import BusinessRPC, Database, DatabaseUnavailable
from backend.memory import RetainResult, RetainState, VerifiedResolution
from backend.outcome_memory import ClosedOutcome, RetentionClaim, RetentionMode
from backend.sentinel import VerifiedOutcome


class InvalidLifecycleDelivery(ValueError):
    """Delivery failed BAND metadata or business envelope validation."""


class DeliveryState(StrEnum):
    WAITING_RECEIPT = "waiting_receipt"
    REGISTERED = "registered"
    RECORDED = "recorded"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class LifecycleReceipt:
    state: DeliveryState
    entity_id: UUID | None = None


class PaymentLifecycleRepository:
    def __init__(self, database: Database, scope: BusinessDispatchScope):
        self._db, self._scope = database, scope

    async def admit_monitor(self, message: PlatformMessage) -> LifecycleReceipt:
        return await self._admit(message, {"MONITOR_COMMITMENT"}, self._scope.sentinel_id)

    async def consume_atlas(self, message: PlatformMessage) -> LifecycleReceipt:
        return await self._admit(message, {"RESOLUTION_RESULT", "VERIFIED", "ESCALATED"}, self._scope.band.atlas_id)

    async def _admit(self, message: PlatformMessage, routes: set[str], recipient: UUID) -> LifecycleReceipt:
        metadata = message.metadata
        mentions = metadata.get("mentions") if isinstance(metadata, dict) else None
        receipt = uuid_string(message.id)
        if (
            receipt is None or message.sender_type != "Agent" or message.message_type != "text"
            or uuid_string(message.room_id) != str(self._scope.band.room_id)
            or not isinstance(mentions, list) or len(mentions) != 1 or not isinstance(mentions[0], dict)
            or uuid_string(mentions[0].get("id")) != str(recipient)
            or mentions[0].get("kind") not in (None, "mention")
            or not isinstance(message.content, str) or len(message.content) > MAX_CONTENT
        ):
            raise InvalidLifecycleDelivery("Untrusted lifecycle delivery")
        try:
            body = validate_business_envelope(LEADING_MENTION.sub("", message.content, count=1))
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise InvalidLifecycleDelivery("Invalid lifecycle envelope") from None
        kind = body["message_type"]
        sender = self._scope.sentinel_id if kind in {"VERIFIED", "ESCALATED"} else self._scope.band.nexus_id
        if kind not in routes or uuid_string(message.sender_id) != str(sender):
            raise InvalidLifecycleDelivery("Untrusted lifecycle route")

        reply = await self._db.business_rpc(BusinessRPC.LIFECYCLE_ADMIT, {
            "p_scope": self._scope.as_record(), "p_receipt_id": receipt, "p_sender_id": str(sender),
            "p_recipient_id": str(recipient), "p_body": body,
        })
        try:
            if not isinstance(reply, dict) or reply.keys() != {"state", "entity_id"}:
                raise ValueError
            state = DeliveryState(reply["state"])
            allowed = {"MONITOR_COMMITMENT": DeliveryState.REGISTERED, "VERIFIED": DeliveryState.CLOSED}
            if state not in (DeliveryState.WAITING_RECEIPT, allowed.get(kind, DeliveryState.RECORDED)):
                raise ValueError
            if state is DeliveryState.WAITING_RECEIPT:
                if reply["entity_id"] is not None:
                    raise ValueError
                return LifecycleReceipt(state)
            return LifecycleReceipt(state, _uuid(reply["entity_id"]))
        except (ValueError, TypeError):
            raise DatabaseUnavailable from None


def _timestamp(value: object) -> datetime:
    if isinstance(value, str) and "T" in value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise DatabaseUnavailable from None
        if parsed.utcoffset() is not None:
            return parsed
    raise DatabaseUnavailable


class PaymentOutcomeMemoryRepository:
    """Persistence used by OutcomeMemory, with no Hindsight SDK calls here."""

    def __init__(self, database: Database):
        self._db = database

    async def load_closed_outcome(self, case_id: UUID) -> ClosedOutcome | None:
        row = await self._db.business_rpc(BusinessRPC.CLOSED_OUTCOME, {"p_case_id": str(case_id)})
        if row is None:
            return None
        if (not isinstance(row, dict) or _uuid(row.get("case_id")) != case_id or row.get("status") != "resolved"
            or row.get("synthetic") is not True or type(row.get("memory_enabled")) is not bool
            or not isinstance(row.get("policy_version"), str) or row.get("resolution") != "refund_settled"):
            raise DatabaseUnavailable
        proof = VerifiedOutcome(
            case_id, _uuid(row.get("commitment_id")), _uuid(row.get("action_id")), _uuid(row.get("evidence_id")),
            _timestamp(row.get("completed_at")), VerifiedResolution.REFUND_SETTLED,
        )
        resolved_at = _timestamp(row.get("resolved_at"))
        if proof.completed_at > resolved_at:
            raise DatabaseUnavailable
        return ClosedOutcome(case_id, "resolved", resolved_at, proof, row["memory_enabled"], row["policy_version"], True)

    async def claim_retention(
        self, outcome: ClosedOutcome, bank_id: str, document_id: str, proposed_operation_id: str,
    ) -> RetentionClaim | None:
        row = await self._db.business_rpc(BusinessRPC.RETENTION_CLAIM, {
            "p_case_id": str(outcome.case_id), "p_evidence_id": str(outcome.verification.evidence_id),
            "p_bank_id": bank_id, "p_document_id": document_id, "p_proposed_operation_id": proposed_operation_id,
        })
        if row is None:
            return None
        if not isinstance(row, dict) or uuid4_string(row.get("operation_id")) is None:
            raise DatabaseUnavailable
        try:
            return RetentionClaim(RetentionMode(row["mode"]), row["operation_id"], _uuid(row.get("fence")))
        except (KeyError, ValueError, TypeError):
            raise DatabaseUnavailable from None

    async def finish_retention(self, claim: RetentionClaim, result: RetainResult) -> None:
        if result.operation_id != claim.operation_id or not isinstance(result.state, RetainState):
            raise DatabaseUnavailable
        response = await self._db.business_rpc(BusinessRPC.RETENTION_FINISH, {
            "p_fence": str(claim.fence), "p_operation_id": claim.operation_id, "p_state": result.state.value,
        })
        if response is not True:
            raise DatabaseUnavailable
