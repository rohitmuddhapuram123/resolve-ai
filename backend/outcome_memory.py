"""Retention worker for already-closed, verified synthetic cases."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from backend.band_handshake import uuid4_string
from backend.memory import CaseExperience, MemoryAdapter, RetainResult, RetainState, SMOKE_TEST_BANK, VerifiedResolution
from backend.sentinel import VerifiedOutcome


@dataclass(frozen=True, slots=True)
class ClosedOutcome:
    case_id: UUID
    status: str
    resolved_at: datetime
    verification: VerifiedOutcome
    memory_enabled: bool
    policy_version: str
    synthetic: bool


class RetentionMode(StrEnum):
    SUBMIT = "submit"
    POLL = "poll"


@dataclass(frozen=True, slots=True)
class RetentionClaim:
    mode: RetentionMode
    operation_id: str
    fence: UUID = field(repr=False)


class OutcomeMemoryRepository(Protocol):
    async def load_closed_outcome(self, case_id: UUID) -> ClosedOutcome | None:
        """Read Atlas's committed closure joined to its immutable verification evidence."""
        ...

    async def claim_retention(
        self, outcome: ClosedOutcome, bank_id: str, document_id: str, proposed_operation_id: str,
    ) -> RetentionClaim | None:
        """Recheck closure and memory policy, then reserve the bank/document key.

        Persist the proposed operation before granting the first SUBMIT lease.
        Interrupted or ambiguous submissions may only get POLL for that original ID.
        """
        ...

    async def finish_retention(self, claim: RetentionClaim, result: RetainResult) -> None:
        """Record the fenced memory result independently of case state."""
        ...


def _experience(case_id: UUID, closure: ClosedOutcome) -> CaseExperience | None:
    proof = closure.verification
    if (
        closure.status != "resolved" or closure.synthetic is not True
        or closure.case_id != case_id or proof.case_id != case_id
        or proof.resolution not in (VerifiedResolution.REFUND_SETTLED, VerifiedResolution.DELIVERY_CONFIRMED)
        or not all(isinstance(value, UUID) and value.int
                   for value in (proof.commitment_id, proof.action_id, proof.evidence_id))
        or not all(isinstance(at, datetime) and at.utcoffset() is not None
                   for at in (proof.completed_at, closure.resolved_at))
        or proof.completed_at > closure.resolved_at
    ):
        return None
    return CaseExperience(f"synthetic-{case_id}", proof.resolution, closure.policy_version)


class OutcomeMemory:
    def __init__(self, repository: OutcomeMemoryRepository, adapter: MemoryAdapter):
        if adapter.bank_id == SMOKE_TEST_BANK:
            raise ValueError("Business outcomes require a dedicated memory bank")
        self._repository, self._adapter = repository, adapter

    async def process(self, case_id: UUID) -> RetainResult | None:
        """Submit once per durable claim; later invocations may only poll the original operation."""
        if not self._adapter.enabled:
            return RetainResult(RetainState.DISABLED)
        if not isinstance(case_id, UUID) or not case_id.int:
            raise ValueError("Invalid closed case ID")
        try:
            closure = await self._repository.load_closed_outcome(case_id)
            if closure is None:
                return None
            if closure.memory_enabled is not True:
                return RetainResult(RetainState.DISABLED)
            experience = _experience(case_id, closure)
            if experience is None:
                return None
            proposed = str(uuid4())
            claim = await self._repository.claim_retention(
                closure, self._adapter.bank_id, experience.synthetic_case_id, proposed,
            )
            if claim is None:
                return None
            if (
                uuid4_string(claim.operation_id) is None or not isinstance(claim.mode, RetentionMode)
                or not isinstance(claim.fence, UUID) or not claim.fence.int
                or (claim.mode is RetentionMode.SUBMIT and claim.operation_id != proposed)
            ):
                return RetainResult(RetainState.UNCERTAIN)
        except Exception:
            return RetainResult(RetainState.UNCERTAIN)

        try:
            if claim.mode is RetentionMode.SUBMIT:
                result = await self._adapter.retain(
                    experience, wait_for_completion=False, operation_id=claim.operation_id,
                )
            else:
                result = await self._adapter.wait_for_retention(claim.operation_id)
            if result.operation_id != claim.operation_id:
                result = RetainResult(RetainState.UNCERTAIN, claim.operation_id)
        except Exception:
            result = RetainResult(RetainState.UNCERTAIN, claim.operation_id)
        try:
            await self._repository.finish_retention(claim, result)
        except Exception:
            return RetainResult(RetainState.UNCERTAIN, claim.operation_id)
        return result
