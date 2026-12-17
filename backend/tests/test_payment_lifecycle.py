"""Offline lifecycle contract tests. Mocked RPC results do not exercise PostgreSQL."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from band.core import PlatformMessage

from backend.business_persistence import BusinessDispatchScope
from backend.database import BusinessTransactionRejected, Database, DatabaseConfig
from backend.dispatch_identity import resolution_dispatch_id
from backend.memory import RetainResult, RetainState
from backend.nexus import NexusScope, Outbound
from backend.outcome_memory import OutcomeMemory
from backend.payment_lifecycle import DeliveryState, InvalidLifecycleDelivery, PaymentLifecycleRepository, PaymentOutcomeMemoryRepository


ROOM, ATLAS, NEXUS, SENTINEL, CASE, WORKFLOW, ACTION, REFERENCE, COMMITMENT, PROOF, RECEIPT, FENCE = (
    uuid4() for _ in range(12)
)
NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
AT = NOW.isoformat()
SCOPE = BusinessDispatchScope("isolated", "offline", NexusScope(ROOM, ATLAS, NEXUS), SENTINEL)


def database(responses):
    calls = []

    async def handle(request):
        name = request.url.path.rsplit("/", 1)[-1]
        calls.append((name, json.loads(request.content)))
        expected, status, body = responses.pop(0)
        assert name == expected
        if callable(body):
            body = body(calls[-1][1])
        return httpx.Response(status, content=json.dumps(body), headers={"Content-Type": "application/json"})

    ref = "a" * 20
    return Database(DatabaseConfig(f"https://{ref}.supabase.co", ref, "sb_secret_test"),
                    transport=httpx.MockTransport(handle)), calls


def monitor():
    return json.loads(Outbound("MONITOR_COMMITMENT", CASE, WORKFLOW, "sentinel", {
        "action_id": str(ACTION), "reference": str(REFERENCE), "action_type": "simulated_refund",
        "promised_action": "verify_refund_settlement", "responsible_party": "sentinel",
        "due_at": AT, "next_check_at": AT, "status": "pending",
    }).encode())


def result():
    return json.loads(Outbound("RESOLUTION_RESULT", CASE, WORKFLOW, "atlas", {
        "status": "awaiting_verification", "reason": "simulated_action_accepted",
        "action_id": str(ACTION), "action_type": "simulated_refund",
    }, resolution_dispatch_id(uuid4())).encode())


def verified():
    return {
        "message_type": "VERIFIED", "sender": "sentinel", "recipient": "atlas",
        "case_id": str(CASE), "correlation_id": str(WORKFLOW),
        "payload": {"commitment_id": str(COMMITMENT), "action_id": str(ACTION), "evidence_id": str(PROOF),
                    "closure_key": f"atlas:close_verified:{CASE}", "resolution": "refund_settled", "completed_at": AT},
    }


def delivery(body, **overrides):
    sender = SENTINEL if body["sender"] == "sentinel" else NEXUS
    recipient = SENTINEL if body["recipient"] == "sentinel" else ATLAS
    return PlatformMessage(**(dict(
        id=str(RECEIPT), room_id=str(ROOM), sender_id=str(sender), sender_type="Agent", sender_name=None,
        message_type="text", created_at=NOW, content="@synthetic/agent " + json.dumps(body),
        metadata={"mentions": [{"id": str(recipient), "kind": "mention"}]},
    ) | overrides))


ADMIT = "admit_payment_lifecycle_delivery"
READ_OUTCOME = "read_closed_payment_outcome"


def reply(state, entity=None):
    return ADMIT, 200, {"state": state, "entity_id": str(entity) if entity else None}


@pytest.mark.parametrize(("method", "body", "state", "entity"), [
    ("admit_monitor", monitor, DeliveryState.REGISTERED, COMMITMENT),
    ("consume_atlas", verified, DeliveryState.CLOSED, CASE),
])
def test_recoverable_admission_and_exact_replay(method, body, state, entity):
    async def run():
        db, calls = database([reply("waiting_receipt"), reply(state, entity), reply(state, entity)])
        try:
            adapter = PaymentLifecycleRepository(db, SCOPE)
            message = delivery(body())
            responses = [await getattr(adapter, method)(message) for _ in range(3)]
            return responses, calls
        finally:
            await db.aclose()

    statuses, calls = asyncio.run(run())
    assert statuses[0].state is DeliveryState.WAITING_RECEIPT and statuses[0].entity_id is None
    assert statuses[1] == statuses[2] and statuses[2].entity_id == entity
    assert calls[0] == calls[1] == calls[2]
    assert calls[0][1]["p_scope"] == SCOPE.as_record()
    assert calls[0][1]["p_receipt_id"] == str(RECEIPT)


@pytest.mark.parametrize("overrides", [
    {"sender_id": str(NEXUS)}, {"room_id": str(uuid4())},
    {"metadata": {"mentions": [{"id": str(SENTINEL)}]}}, {"sender_type": "Human"},
])
def test_atlas_rejects_unauthorized_verified_deliveries_before_rpc(overrides):
    async def run():
        db, calls = database([])
        try:
            with pytest.raises(InvalidLifecycleDelivery):
                await PaymentLifecycleRepository(db, SCOPE).consume_atlas(delivery(verified(), **overrides))
            return calls
        finally:
            await db.aclose()

    assert asyncio.run(run()) == []


def test_atlas_acceptance_records_without_closing_or_starting_memory():
    async def run():
        db, calls = database([reply("recorded", CASE)])
        try:
            response = await PaymentLifecycleRepository(db, SCOPE).consume_atlas(delivery(result()))
            return response, calls
        finally:
            await db.aclose()

    response, calls = asyncio.run(run())
    assert response.state is DeliveryState.RECORDED
    [(operation, args)] = calls
    assert operation == ADMIT and args["p_body"]["payload"]["status"] == "awaiting_verification"


@pytest.mark.parametrize("payload", [
    {"status": "denied", "reason": "refund_denied"},
    {"status": "escalated", "reason": "missing_evidence"},
    {"status": "escalated", "reason": "simulated_action_rejected", "action_id": str(ACTION),
     "action_type": "simulated_refund"},
    {"status": "uncertain", "reason": "reconcile_before_retry", "action_id": str(ACTION),
     "action_type": "simulated_refund"},
])
def test_atlas_non_acceptance_uses_existing_result_wire_and_records_without_closing(payload):
    async def run():
        db, calls = database([reply("waiting_receipt"), reply("recorded", CASE)])
        try:
            adapter = PaymentLifecycleRepository(db, SCOPE)
            body = result() | {"payload": payload}
            message = delivery(body)
            states = [(await adapter.consume_atlas(message)).state for _ in range(2)]
            return states, calls, body
        finally:
            await db.aclose()

    states, calls, body = asyncio.run(run())
    assert states == [DeliveryState.WAITING_RECEIPT, DeliveryState.RECORDED]
    assert calls[0] == calls[1]
    assert calls[0][0] == ADMIT and calls[0][1]["p_body"] == body


def test_result_still_requires_f01_dispatch_and_f02_status_reason_match():
    async def run():
        db, calls = database([])
        try:
            adapter = PaymentLifecycleRepository(db, SCOPE)
            body = result()
            body["payload"]["reason"] = "refund_denied"
            with pytest.raises(InvalidLifecycleDelivery):
                await adapter.consume_atlas(delivery(body))
            body = result()
            body.pop("dispatch_id")
            with pytest.raises(InvalidLifecycleDelivery):
                await adapter.consume_atlas(delivery(body))
            return calls
        finally:
            await db.aclose()

    assert asyncio.run(run()) == []


@pytest.mark.parametrize(("method", "body"), [
    ("admit_monitor", lambda: monitor() | {"payload": monitor()["payload"] | {"reference": str(uuid4())}}),
    ("consume_atlas", lambda: verified() | {"correlation_id": str(uuid4())}),
    ("consume_atlas", lambda: verified() | {"payload": verified()["payload"] | {"evidence_id": str(uuid4())}}),
])
def test_conflicting_delivery_propagates_rejection_without_applying_or_retrying(method, body):
    async def run():
        db, calls = database([(ADMIT, 409, {"code": "P7501", "details": "private detail"})])
        try:
            with pytest.raises(BusinessTransactionRejected) as rejection:
                await getattr(PaymentLifecycleRepository(db, SCOPE), method)(delivery(body()))
            assert rejection.value.code == "P7501" and "private detail" not in str(rejection.value)
            return calls
        finally:
            await db.aclose()

    assert len(asyncio.run(run())) == 1


def closed_row(**changes):
    return dict(case_id=str(CASE), status="resolved", resolved_at=AT, synthetic=True, policy_version="v1",
                memory_enabled=True, commitment_id=str(COMMITMENT), action_id=str(ACTION), evidence_id=str(PROOF),
                completed_at=AT, resolution="refund_settled") | changes


@pytest.mark.parametrize("disabled_at", ["adapter", "case"])
def test_memory_off_skips_submission_and_polling(disabled_at):
    async def run():
        responses = [] if disabled_at == "adapter" else [(READ_OUTCOME, 200, closed_row(memory_enabled=False))]
        db, calls = database(responses)
        memory = SimpleNamespace(enabled=disabled_at != "adapter", bank_id="offline-bank",
                                 retain=AsyncMock(), wait_for_retention=AsyncMock(), recall=AsyncMock())
        try:
            response = await OutcomeMemory(PaymentOutcomeMemoryRepository(db), memory).process(CASE)
            assert response.state is RetainState.DISABLED
            memory.retain.assert_not_awaited()
            memory.wait_for_retention.assert_not_awaited()
            memory.recall.assert_not_awaited()
            return calls
        finally:
            await db.aclose()

    assert len(asyncio.run(run())) == (0 if disabled_at == "adapter" else 1)


def test_resume_uses_original_operation_and_retention_failure_does_not_touch_case():
    operation_id = str(uuid4())

    async def run():
        db, calls = database([
            (READ_OUTCOME, 200, closed_row()),
            ("claim_payment_outcome_retention", 200, {"mode": "poll", "operation_id": operation_id, "fence": str(FENCE)}),
            ("finish_payment_outcome_retention", 200, True),
        ])
        memory = SimpleNamespace(enabled=True, bank_id="offline-bank", retain=AsyncMock(), recall=AsyncMock(),
                                 wait_for_retention=AsyncMock(side_effect=RuntimeError("offline failure")))
        try:
            response = await OutcomeMemory(PaymentOutcomeMemoryRepository(db), memory).process(CASE)
            memory.retain.assert_not_awaited()
            memory.recall.assert_not_awaited()
            memory.wait_for_retention.assert_awaited_once_with(operation_id)
            return response, calls
        finally:
            await db.aclose()

    response, calls = asyncio.run(run())
    assert response == RetainResult(RetainState.UNCERTAIN, operation_id)
    assert calls[1][1]["p_proposed_operation_id"] != operation_id
    assert calls[2] == ("finish_payment_outcome_retention", {
        "p_fence": str(FENCE), "p_operation_id": operation_id, "p_state": "uncertain",
    })


def test_accepted_submission_is_persisted_separately_from_completed_poll():
    async def run():
        persisted = []

        def submit(args):
            persisted.append(args["p_proposed_operation_id"])
            return {"mode": "submit", "operation_id": persisted[0], "fence": str(FENCE)}

        def poll(_):
            return {"mode": "poll", "operation_id": persisted[0], "fence": str(uuid4())}

        async def retain(experience, *, wait_for_completion, operation_id):
            assert not wait_for_completion and operation_id == persisted[0]
            assert experience.synthetic_case_id == f"synthetic-{CASE}"
            return RetainResult(RetainState.ACCEPTED, operation_id)

        async def wait(operation_id):
            assert operation_id == persisted[0]
            return RetainResult(RetainState.COMPLETED, operation_id)

        db, calls = database([
            (READ_OUTCOME, 200, closed_row()), ("claim_payment_outcome_retention", 200, submit),
            ("finish_payment_outcome_retention", 200, True),
            (READ_OUTCOME, 200, closed_row()), ("claim_payment_outcome_retention", 200, poll),
            ("finish_payment_outcome_retention", 200, True),
        ])
        memory = SimpleNamespace(enabled=True, bank_id="offline-bank", retain=AsyncMock(side_effect=retain),
                                 wait_for_retention=AsyncMock(side_effect=wait))
        try:
            worker = OutcomeMemory(PaymentOutcomeMemoryRepository(db), memory)
            states = [(await worker.process(CASE)).state for _ in range(2)]
            assert memory.retain.await_count == memory.wait_for_retention.await_count == 1
            return states, calls
        finally:
            await db.aclose()

    states, calls = asyncio.run(run())
    assert states == [RetainState.ACCEPTED, RetainState.COMPLETED]
    assert [calls[index][1]["p_state"] for index in (2, 5)] == ["accepted", "completed"]
    assert calls[2][1]["p_operation_id"] == calls[5][1]["p_operation_id"]
