"""PostgREST adapters for business-owned Atlas claims and Nexus admission."""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from band.core import PlatformMessage

from backend.atlas import CaseAssignment, Evidence, Finding, InvestigationEvent, InvestigationResult, IssueType, Outcome
from backend.business_evidence import BusinessEvidenceRepository
from backend.database import BusinessRPC, Database, DatabaseUnavailable
from backend.dispatch_identity import investigation_dispatch_id, resolution_dispatch_id
from backend.nexus import NexusScope, parse_handoff


@dataclass(frozen=True, slots=True)
class BusinessDispatchScope:
    deployment_id: str
    band_authority: str
    band: NexusScope
    sentinel_id: UUID

    def __post_init__(self) -> None:
        for name in (self.deployment_id, self.band_authority):
            if not isinstance(name, str) or not name.strip() or len(name) > 160 or not name.isprintable():
                raise ValueError("Invalid business scope")
        if not isinstance(self.sentinel_id, UUID) or not self.sentinel_id.int or self.sentinel_id in (
            self.band.room_id, self.band.atlas_id, self.band.nexus_id,
        ):
            raise ValueError("Invalid Sentinel scope")

    def as_record(self) -> dict[str, str]:
        return {
            "deployment_id": self.deployment_id, "band_authority": self.band_authority,
            "room_id": str(self.band.room_id), "atlas_id": str(self.band.atlas_id),
            "nexus_id": str(self.band.nexus_id), "sentinel_id": str(self.sentinel_id),
        }


def _uuid(result: object) -> UUID:
    if isinstance(result, str) and len(result) == 36:
        try:
            identifier = UUID(result)
        except ValueError:
            raise DatabaseUnavailable from None
        if identifier.int and str(identifier) == result:
            return identifier
    raise DatabaseUnavailable


class AtlasPaymentRepository:
    def __init__(self, database: Database, scope: BusinessDispatchScope, *, payment_grace: timedelta):
        grace = payment_grace.total_seconds()
        if not 1 <= grace <= 86400 or not grace.is_integer():
            raise ValueError("Payment grace must be a whole number of seconds in range")
        self._db, self._scope, self._grace = database, scope, int(grace)
        self._evidence = BusinessEvidenceRepository(database)

    def _event_claim(self, event: InvestigationEvent, claim: UUID) -> dict:
        if event.issue_type is not IssueType.PAYMENT_MISMATCH:
            raise ValueError("Only payment mismatch persistence is supported")
        return {"p_deployment": self._scope.deployment_id, "p_event_key": event.event_key, "p_fence": str(claim)}

    async def claim_event(self, event: InvestigationEvent) -> UUID | None:
        if event.issue_type is not IssueType.PAYMENT_MISMATCH:
            raise ValueError("Only payment mismatch persistence is supported")
        result = await self._db.business_rpc(BusinessRPC.ATLAS_CLAIM, {
            "p_scope": self._scope.as_record(), "p_event_key": event.event_key,
            "p_customer_id": str(event.customer_id), "p_payment_id": str(event.subject_id),
            "p_workflow_id": str(event.correlation_id), "p_grace_seconds": self._grace,
        })
        return None if result is None else _uuid(result)

    async def load_evidence(self, event: InvestigationEvent) -> Evidence | None:
        return await self._evidence.load_evidence(event)

    async def get_or_create_case(self, event: InvestigationEvent, claim: UUID, finding: Finding) -> CaseAssignment:
        if finding.issue_type is not event.issue_type or finding.outcome is not Outcome.ACTIONABLE:
            raise ValueError("Case assignment requires an actionable payment finding")
        result = await self._db.business_rpc(BusinessRPC.ATLAS_CASE, self._event_claim(event, claim))
        if not isinstance(result, dict) or type(result.get("memory_enabled")) is not bool:
            raise DatabaseUnavailable
        return CaseAssignment(_uuid(result.get("case_id")), result["memory_enabled"])

    async def finish_event(self, event: InvestigationEvent, claim: UUID, result: InvestigationResult) -> None:
        message = result.nexus_message
        if (result.finding.issue_type is not event.issue_type
            or (message is not None) != (result.finding.outcome is Outcome.ACTIONABLE)
            or (message is not None and (
                message.case_id != result.case_id or message.correlation_id != event.correlation_id
                or message.issue_type is not event.issue_type or message.dispatch_id != investigation_dispatch_id(event.event_key)
            ))):
            raise ValueError("Investigation result does not match its source event")
        outbound_id = uuid4() if message is not None else None
        response = await self._db.business_rpc(BusinessRPC.ATLAS_FINISH, {
            **self._event_claim(event, claim), "p_outcome": result.finding.outcome.value,
            "p_outbound_id": str(outbound_id) if outbound_id else None,
            "p_dispatch_id": str(message.dispatch_id) if message else None,
            "p_content": message.encode() if message else None,
        })
        if response is not True:
            raise DatabaseUnavailable


class NexusAdmission(StrEnum):
    WAITING_RECEIPT = "waiting_receipt"
    FINISHED = "finished"


class NexusPaymentRepository:
    def __init__(self, database: Database, scope: BusinessDispatchScope):
        self._db, self._scope = database, scope

    async def admit(self, message: PlatformMessage) -> NexusAdmission:
        request = parse_handoff(message, self._scope.band)
        if request.issue_type is not IssueType.PAYMENT_MISMATCH:
            raise ValueError("Only payment mismatch persistence is supported")
        result = await self._db.business_rpc(BusinessRPC.NEXUS_ADMIT, {
            "p_scope": self._scope.as_record(), "p_receipt_id": str(request.transport_id),
            "p_case_id": str(request.case_id), "p_workflow_id": str(request.correlation_id),
            "p_dispatch_id": str(request.dispatch_id),
            "p_result_dispatch_id": str(resolution_dispatch_id(request.transport_id)),
        })
        try:
            return NexusAdmission(result)
        except (ValueError, TypeError):
            raise DatabaseUnavailable from None
