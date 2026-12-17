"""Offline Sentinel and verified-outcome memory tests."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from band.core import PlatformMessage
from hindsight_client_api.models import OperationStatusResponse, RetainResponse

from backend.business_policy import Action
from backend.memory import MemoryAdapter, RetainState, SMOKE_TEST_BANK, VerifiedResolution
from backend.nexus import Outbound
from backend.outcome_memory import ClosedOutcome, OutcomeMemory, RetentionClaim, RetentionMode
from backend.sentinel import (
    Commitment, CompletionEvidence, EvidenceState, FollowupClaim, InvalidMonitorMessage, MonitorState,
    Sentinel, SentinelScope, VerifiedOutcome,
)

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
DUE = NOW - timedelta(seconds=5)
ACCEPTED = NOW - timedelta(minutes=1)
SCOPE = SentinelScope(uuid4(), uuid4(), uuid4(), uuid4())
CASE, CORRELATION, COMMITMENT, ACTION, REFERENCE, CUSTOMER, SUBJECT, ORDER, PROOF = [uuid4() for _ in range(9)]
RESERVATION = uuid4()
REFUND = Commitment(
    COMMITMENT, SCOPE.room_id, CASE, CORRELATION, ACTION, REFERENCE, Action.REFUND,
    CUSTOMER, SUBJECT, None, ACCEPTED, DUE, NOW, 0,
)
SHIPMENT = replace(REFUND, kind=Action.LOGISTICS_TICKET, order_id=ORDER)
BANK = "resolveai-business-outcomes"


def completed(commitment):
    return CompletionEvidence(
        PROOF, commitment.action_id, commitment.reference, commitment.customer_id, commitment.subject_id,
        commitment.order_id, "settled" if commitment.kind is Action.REFUND else "delivered", NOW,
    )


def event(content, sender, **changes):
    attrs = dict(
        id=str(uuid4()), room_id=str(SCOPE.room_id), content=content, sender_id=str(sender),
        sender_type="Agent", sender_name=None, message_type="text", created_at=NOW,
        metadata={"mentions": [{"id": str(SCOPE.sentinel_id), "kind": "mention"}]},
    )
    return PlatformMessage(**(attrs | changes))


def monitor(**changes):
    wire = Outbound("MONITOR_COMMITMENT", CASE, CORRELATION, "sentinel", {
        "action_id": str(ACTION), "reference": str(REFERENCE), "action_type": Action.REFUND.value,
        "promised_action": "verify_refund_settlement", "responsible_party": "sentinel",
        "status": "pending", "due_at": DUE.isoformat(), "next_check_at": NOW.isoformat(),
    }).encode()
    return event("@synthetic/sentinel " + wire, SCOPE.nexus_id, **changes)


def followup(commitment=REFUND, *, payload_changes=None, body_changes=None, **changes):
    body = {
        "message_type": "FOLLOWUP_DUE", "case_id": str(commitment.case_id),
        "correlation_id": str(RESERVATION), "sender": "dispatcher", "recipient": "sentinel",
        "payload": {"commitment_id": str(commitment.id), "scheduled_for": commitment.next_check_at.isoformat()},
    }
    body["payload"].update(payload_changes or {})
    return event(json.dumps(body | (body_changes or {})), SCOPE.dispatcher_id, **changes)


class Repo:
    def __init__(self, commitment=REFUND, evidence=None):
        self.commitment = commitment
        self.evidence = evidence
        self.registered = []
        self.claims = []
        self.slots = set()
        self.reads = 0
        self.finished = []
        self.finish_stale = False

    async def register(self, request):
        self.registered.append(request)
        c = self.commitment
        expected = (c.case_id, c.correlation_id, c.action_id, c.reference, c.kind, c.due_at, c.next_check_at)
        actual = (request.delivery.case_id, request.delivery.correlation_id, request.action_id,
                  request.reference, request.kind, request.due_at, request.next_check_at)
        return c.id if actual == expected else None

    async def claim_followup(self, request, now):
        self.claims.append(request)
        c = self.commitment
        slot = (request.commitment_id, request.scheduled_for)
        if slot in self.slots:
            return None
        self.slots.add(slot)
        return FollowupClaim(c, uuid4(), RESERVATION)

    async def load_completion(self, commitment):
        self.reads += 1
        await asyncio.sleep(0)
        if isinstance(self.evidence, Exception):
            raise self.evidence
        return self.evidence

    async def finish(self, claim, result, now):
        if self.finish_stale:
            return False
        assert claim.commitment == self.commitment
        self.finished.append(result)
        if result.state is MonitorState.REMINDER:
            self.commitment = replace(self.commitment, reminder_count=result.reminder_number,
                                      next_check_at=now + timedelta(seconds=10))
        return True


def run(repo, message, now=NOW):
    return asyncio.run(Sentinel(SCOPE, repo).handle(message, now=now))


def test_nexus_monitor_registers_against_persisted_action_and_checks_no_completion():
    repo = Repo()
    result = run(repo, monitor())
    assert (result.state, result.commitment_id) == (MonitorState.REGISTERED, COMMITMENT)
    assert repo.registered[0].reference == REFERENCE and repo.reads == 0
    wrong = Repo(replace(REFUND, reference=uuid4()))
    assert run(wrong, monitor()).state is MonitorState.IGNORED


@pytest.mark.parametrize(
    ("commitment", "resolution"),
    [(REFUND, VerifiedResolution.REFUND_SETTLED), (SHIPMENT, VerifiedResolution.DELIVERY_CONFIRMED)],
)
def test_authoritative_outcome_prepares_verified_for_atlas(commitment, resolution):
    repo = Repo(commitment, completed(commitment))
    result = run(repo, followup(commitment))
    assert result.state is MonitorState.VERIFIED and result.evidence is EvidenceState.COMPLETED
    assert repo.claims[0].reservation_id == RESERVATION != CORRELATION
    assert result.verification.resolution is resolution
    assert repo.finished == [result]
    assert json.loads(result.band_message) == {
        "message_type": "VERIFIED", "case_id": str(CASE), "correlation_id": str(CORRELATION),
        "sender": "sentinel", "recipient": "atlas",
        "payload": {
            "commitment_id": str(COMMITMENT), "action_id": str(ACTION), "evidence_id": str(PROOF),
            "resolution": resolution.value, "completed_at": "2026-12-17T12:00:00Z",
            "closure_key": f"atlas:close_verified:{CASE}",
        },
    }


def test_three_persisted_reminders_then_escalation_without_another_reminder():
    repo = Repo(evidence=replace(completed(REFUND), status="processing", completed_at=None))
    results = [run(repo, followup(repo.commitment), now=repo.commitment.next_check_at) for _ in range(4)]
    assert [r.state for r in results] == [MonitorState.REMINDER] * 3 + [MonitorState.ESCALATED]
    assert [r.idempotency_key for r in results[:3]] == [f"sentinel:reminder:{COMMITMENT}:{i}" for i in (1, 2, 3)]
    assert results[-1].idempotency_key == f"sentinel:escalate:{COMMITMENT}"
    assert repo.commitment.reminder_count == 3 and all(r.verification is None for r in results)
    wire = json.loads(results[-1].band_message)
    assert wire["correlation_id"] == str(CORRELATION)
    assert (wire["message_type"], wire["recipient"], wire["payload"]["reason"]) == (
        "ESCALATED", "atlas", "reminder_limit_reached",
    )


@pytest.mark.parametrize(
    ("evidence", "label"),
    [
        (None, EvidenceState.UNAVAILABLE),
        (RuntimeError("private repository detail"), EvidenceState.UNAVAILABLE),
        (replace(completed(REFUND), customer_id=uuid4()), EvidenceState.INCONSISTENT),
        (replace(completed(REFUND), reference=uuid4()), EvidenceState.INCONSISTENT),
        (replace(completed(REFUND), completed_at=None), EvidenceState.INCONSISTENT),
        (replace(completed(REFUND), completed_at=ACCEPTED - timedelta(seconds=1)), EvidenceState.INCONSISTENT),
        (replace(completed(REFUND), status="failed", completed_at=None), EvidenceState.FAILED),
    ],
)
def test_noncompletion_evidence_escalates_without_verifying_or_reminding(evidence, label):
    repo = Repo(evidence=evidence)
    result = run(repo, followup())
    assert result.state is MonitorState.ESCALATED and result.evidence is label
    assert result.verification is None and result.reminder_number is None
    assert "private repository" not in result.band_message


def test_before_due_pending_waits_and_future_check_is_ignored():
    early = replace(REFUND, due_at=NOW + timedelta(seconds=20))
    repo = Repo(early, replace(completed(early), status="pending", completed_at=None))
    assert run(repo, followup(early)).state is MonitorState.WAITING
    future = replace(early, next_check_at=NOW + timedelta(seconds=10))
    repo = Repo(future, completed(future))
    assert run(repo, followup(future)).state is MonitorState.IGNORED
    assert repo.reads == 0 and not repo.finished


@pytest.mark.parametrize(
    "message",
    [
        monitor(sender_id=str(SCOPE.dispatcher_id)), followup(sender_id=str(SCOPE.nexus_id)),
        monitor(sender_type="User"), monitor(room_id=str(uuid4())), monitor(metadata={}),
        followup(payload_changes={"commitment_id": "broken"}),
        followup(body_changes={"correlation_id": "broken"}),
        followup(body_changes={"recipient": "atlas"}),
    ],
)
def test_rejects_unauthorized_and_invalid_messages(message):
    repo = Repo()
    with pytest.raises(InvalidMonitorMessage):
        run(repo, message)
    assert not repo.registered and not repo.claims


@pytest.mark.parametrize(
    "changes", [{"case_id": str(uuid4())}, {"correlation_id": str(uuid4())}],
)
def test_valid_but_mismatched_dispatch_ids_do_not_check_or_verify(changes):
    repo = Repo(evidence=completed(REFUND))
    assert run(repo, followup(body_changes=changes)).state is MonitorState.IGNORED
    assert repo.reads == 0 and not repo.finished


def test_duplicate_concurrent_followups_only_finish_one_slot():
    repo = Repo(evidence=completed(REFUND))

    async def process():
        agent = Sentinel(SCOPE, repo)
        return await asyncio.gather(agent.handle(followup(), now=NOW), agent.handle(followup(), now=NOW))

    results = asyncio.run(process())
    assert [r.state for r in results] == [MonitorState.VERIFIED, MonitorState.IGNORED]
    assert len(repo.finished) == repo.reads == 1


def test_stale_finish_withholds_verified_message():
    repo = Repo(evidence=completed(REFUND))
    repo.finish_stale = True
    result = run(repo, followup())
    assert result.state is MonitorState.IGNORED and not result.band_message


VERIFIED = VerifiedOutcome(CASE, COMMITMENT, ACTION, PROOF, NOW, VerifiedResolution.REFUND_SETTLED)
CLOSED = ClosedOutcome(CASE, "resolved", NOW, VERIFIED, True, "v1", True)


class MemoryRepo:
    def __init__(self, closure=CLOSED, *, fail_finish=False):
        self.closure = closure
        self.fail_finish = fail_finish
        self.operation = None
        self.documents = []
        self.finished = []

    async def load_closed_outcome(self, case_id):
        return self.closure

    async def claim_retention(self, outcome, bank_id, document_id, operation_id):
        assert outcome is self.closure and bank_id == BANK
        self.documents.append(document_id)
        if self.operation is None:
            self.operation = operation_id
            return RetentionClaim(RetentionMode.SUBMIT, operation_id, uuid4())
        return RetentionClaim(RetentionMode.POLL, self.operation, uuid4())

    async def finish_retention(self, claim, result):
        if self.fail_finish:
            raise RuntimeError("private store detail")
        self.finished.append((claim, result))


def adapter(*, enabled=True, bank=BANK, error=None):
    client = AsyncMock()
    async def accept(bank_id, request, timeout):
        if error is not None:
            raise error
        return RetainResponse(
            success=True, bank_id=bank_id, items_count=1, var_async=True, operation_id=request.operation_id,
        )

    async def status(bank_id, operation_id, timeout):
        return OperationStatusResponse(
            operation_id=operation_id, status="completed", operation_type="batch_retain",
        )

    client.retain.side_effect = accept
    client.operation_status.side_effect = status
    return MemoryAdapter(enabled=enabled, bank_id=bank, allowed_banks={bank}, client=client), client


@pytest.mark.parametrize("resolution", [VerifiedResolution.REFUND_SETTLED, VerifiedResolution.DELIVERY_CONFIRMED])
def test_acceptance_then_same_operation_poll_and_redacted_retention(resolution):
    memory, client = adapter()
    repo = MemoryRepo(replace(CLOSED, verification=replace(VERIFIED, resolution=resolution)))
    worker = OutcomeMemory(repo, memory)

    async def process():
        accepted = await worker.process(CASE)
        assert accepted.state is RetainState.ACCEPTED
        client.operation_status.assert_not_awaited()
        return accepted, await worker.process(CASE)

    accepted, confirmed = asyncio.run(process())
    assert confirmed.state is RetainState.COMPLETED and accepted.operation_id == confirmed.operation_id == repo.operation
    client.retain.assert_awaited_once()
    client.operation_status.assert_awaited_once()
    _, request, _ = client.retain.await_args.args
    [item] = request.items
    assert item.document_id == f"synthetic-{CASE}" and repo.documents == [item.document_id] * 2
    serialized = item.content.actual_instance
    assert set(json.loads(serialized)) == {
        "synthetic_case_id", "issue_type", "context", "action", "verified_outcome", "policy_version", "lesson",
    }
    assert all(str(identifier) not in serialized for identifier in (CUSTOMER, SUBJECT, ACTION, REFERENCE, PROOF))
    assert [result.state for _, result in repo.finished] == [RetainState.ACCEPTED, RetainState.COMPLETED]


@pytest.mark.parametrize(
    ("enabled", "closure"),
    [
        (False, CLOSED), (True, replace(CLOSED, memory_enabled=False)), (True, None),
        (True, replace(CLOSED, status="awaiting_verification")), (True, replace(CLOSED, synthetic=False)),
        (True, replace(CLOSED, verification=replace(VERIFIED, case_id=uuid4()))),
        (True, replace(CLOSED, resolved_at=ACCEPTED)),
    ],
)
def test_memory_off_and_unverified_outcomes_never_reach_hindsight(enabled, closure):
    memory, client = adapter(enabled=enabled)
    repo = MemoryRepo(closure)
    asyncio.run(OutcomeMemory(repo, memory).process(CASE))
    assert not repo.documents
    client.retain.assert_not_awaited()
    client.operation_status.assert_not_awaited()


@pytest.mark.parametrize("persist_failure", [False, True])
def test_memory_failure_keeps_business_closure_and_does_not_resubmit(persist_failure):
    memory, client = adapter(error=None if persist_failure else TimeoutError("untrusted service detail"))
    repo = MemoryRepo(fail_finish=persist_failure)
    worker = OutcomeMemory(repo, memory)

    async def process():
        first = await worker.process(CASE)
        assert first.state is RetainState.UNCERTAIN
        repo.fail_finish = False
        return first, await worker.process(CASE)

    first, later = asyncio.run(process())
    assert first.operation_id == later.operation_id == repo.operation
    assert repo.closure == CLOSED
    client.retain.assert_awaited_once()
    client.operation_status.assert_awaited_once()


def test_outcome_memory_refuses_the_smoke_test_bank():
    memory, client = adapter(bank=SMOKE_TEST_BANK)
    with pytest.raises(ValueError, match="dedicated memory bank"):
        OutcomeMemory(MemoryRepo(), memory)
    client.retain.assert_not_awaited()
