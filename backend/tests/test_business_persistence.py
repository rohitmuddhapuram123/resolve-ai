"""Offline adapter contract tests. HTTP doubles do not prove SQL locking."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from band.core import PlatformMessage

from backend.atlas import (
    Finding, InvestigationEvent, InvestigationResult, IssueType, NexusMessage, NextAction, Outcome, Priority,
)
from backend.business_persistence import AtlasPaymentRepository, BusinessDispatchScope, NexusAdmission, NexusPaymentRepository
from backend.database import BusinessTransactionRejected, Database, DatabaseConfig
from backend.dispatch_identity import investigation_dispatch_id, resolution_dispatch_id
from backend.nexus import InvalidHandoff, NexusScope


ROOM, ATLAS, NEXUS, SENTINEL, CUSTOMER, PAYMENT, WORKFLOW, CASE, FENCE, RECEIPT = [uuid4() for _ in range(10)]
SCOPE = BusinessDispatchScope("isolated", "offline", NexusScope(ROOM, ATLAS, NEXUS), SENTINEL)
EVENT = InvestigationEvent("source-payment", WORKFLOW, IssueType.PAYMENT_MISMATCH, CUSTOMER, PAYMENT)
SUMMARY = "Captured payment has no associated order after the grace period."
FINDING = Finding(EVENT.issue_type, Outcome.ACTIONABLE, SUMMARY, NextAction.CHECK_RECONCILIATION, Priority.HIGH)
DRAFT = NexusMessage(
    CASE, WORKFLOW, EVENT.issue_type, Priority.HIGH, SUMMARY, NextAction.CHECK_RECONCILIATION,
    investigation_dispatch_id(EVENT.event_key),
)
RESULT = InvestigationResult(FINDING, CASE, nexus_message=DRAFT)


def database(responses):
    requests = []

    async def rpc(request):
        name = request.url.path.rsplit("/", 1)[-1]
        args = json.loads(request.content)
        requests.append((name, args))
        status, body = responses[name].pop(0)
        return httpx.Response(status, content=json.dumps(body), headers={"Content-Type": "application/json"})

    project = "a" * 20
    return Database(DatabaseConfig(f"https://{project}.supabase.co", project, "sb_secret_test"),
                    transport=httpx.MockTransport(rpc)), requests


def atlas(db):
    return AtlasPaymentRepository(db, SCOPE, payment_grace=timedelta(minutes=2))


def message(sender=ATLAS):
    return PlatformMessage(
        id=str(RECEIPT), room_id=str(ROOM), content=DRAFT.encode(), sender_id=str(sender),
        sender_type="Agent", sender_name=None, message_type="text", created_at=datetime(2026, 12, 17, tzinfo=UTC),
        metadata={"mentions": [{"id": str(NEXUS), "kind": "mention"}]},
    )


def test_concurrent_claim_requests_use_the_same_source_identity():
    async def run():
        db, requests = database({"claim_atlas_payment_event": [(200, str(FENCE)), (200, None)]})
        try:
            claims = await asyncio.gather(atlas(db).claim_event(EVENT), atlas(db).claim_event(EVENT))
            return claims, requests
        finally:
            await db.aclose()

    claims, requests = asyncio.run(run())
    assert set(claims) == {FENCE, None}
    assert len(requests) == 2 and requests[0] == requests[1]
    assert requests[0][1]["p_scope"] == SCOPE.as_record()


def test_duplicate_case_calls_use_one_rpc_with_same_fence_and_case():
    async def run():
        assigned = {"case_id": str(CASE), "memory_enabled": False}
        db, requests = database({"get_atlas_payment_case": [(200, assigned), (200, assigned)]})
        try:
            repo = atlas(db)
            return [await repo.get_or_create_case(EVENT, FENCE, FINDING) for _ in range(2)], requests
        finally:
            await db.aclose()

    results, requests = asyncio.run(run())
    assert results[0] == results[1] and results[0].id == CASE
    assert requests[0] == requests[1]
    assert requests[0][1]["p_fence"] == str(FENCE)


@pytest.mark.parametrize("code", ["P7502", "P7501", "23514"])
def test_atlas_finish_propagates_stale_fence_and_conflicting_enqueue_without_retry(code):
    async def run():
        db, requests = database({"finish_atlas_payment_event": [(400, {"code": code, "message": "private detail"})]})
        try:
            with pytest.raises(BusinessTransactionRejected) as rejected:
                await atlas(db).finish_event(EVENT, FENCE, RESULT)
            assert rejected.value.code == code and "private detail" not in str(rejected.value)
            return requests
        finally:
            await db.aclose()

    [(name, args)] = asyncio.run(run())
    assert name == "finish_atlas_payment_event"
    assert args["p_fence"] == str(FENCE)
    assert args["p_content"] == DRAFT.encode()
    assert args["p_dispatch_id"] == str(DRAFT.dispatch_id)


def test_early_nexus_admission_replays_without_a_business_action_rpc():
    async def run():
        db, requests = database({"admit_nexus_payment_delivery": [(200, "waiting_receipt"), (200, "waiting_receipt")]})
        try:
            repo = NexusPaymentRepository(db, SCOPE)
            return [await repo.admit(message()) for _ in range(2)], requests
        finally:
            await db.aclose()

    replies, requests = asyncio.run(run())
    assert replies == [NexusAdmission.WAITING_RECEIPT] * 2
    assert requests[0] == requests[1]
    assert requests[0][1]["p_receipt_id"] == str(RECEIPT)
    assert requests[0][1]["p_result_dispatch_id"] == str(resolution_dispatch_id(RECEIPT))


def test_wrong_nexus_sender_never_enters_admission():
    async def run():
        db, requests = database({})
        try:
            with pytest.raises(InvalidHandoff):
                await NexusPaymentRepository(db, SCOPE).admit(message(sender=SENTINEL))
            return requests
        finally:
            await db.aclose()

    assert asyncio.run(run()) == []


def test_conflicting_nexus_receipt_is_not_retried_or_treated_as_admitted():
    async def run():
        db, requests = database({"admit_nexus_payment_delivery": [(400, {"code": "P7501"})]})
        try:
            with pytest.raises(BusinessTransactionRejected) as rejected:
                await NexusPaymentRepository(db, SCOPE).admit(message())
            assert rejected.value.code == "P7501"
            return requests
        finally:
            await db.aclose()

    assert len(asyncio.run(run())) == 1
