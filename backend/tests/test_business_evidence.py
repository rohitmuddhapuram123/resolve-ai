"""Offline evidence contract checks with an isolated, synthetic HTTP transport."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import pytest

from backend.atlas import InvestigationEvent, IssueType, Outcome, evaluate
from backend.business_evidence import BusinessEvidenceRepository, EvidenceFact, EvidenceInvalid, EvidenceKind
from backend.business_policy import Action, PolicyStop, RefundPlan, ResolutionContext, decide
from backend.database import BusinessEvidenceConflict, Database, DatabaseConfig, DatabaseUnavailable
from backend.sentinel import Commitment, EvidenceState, classify


def uid(value):
    return UUID(int=value)


CUSTOMER, PAYMENT, CORRELATION, ACTION, REFERENCE, ORDER, SHIPMENT = map(uid, range(10, 17))
NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)
PAST = NOW - timedelta(minutes=5)
ACCEPTED = NOW - timedelta(minutes=1)
GRACE = timedelta(minutes=2)
AMOUNT = Decimal("19.20")
EVENT = InvestigationEvent("isolated-synthetic", CORRELATION, IssueType.PAYMENT_MISMATCH, CUSTOMER, PAYMENT)
CAPTURE = EvidenceFact(uid(30), EvidenceKind.PAYMENT_CAPTURED, CUSTOMER, PAYMENT, PAST, True,
                       amount=AMOUNT, currency="INR")
AUTHORIZATION = replace(CAPTURE, id=uid(31), kind=EvidenceKind.REFUND_AUTHORIZED)
SETTLEMENT = replace(
    CAPTURE, id=uid(32), kind=EvidenceKind.REFUND_SETTLED, occurred_at=NOW, action_id=ACTION, reference=REFERENCE,
)
DELIVERY = EvidenceFact(
    uid(33), EvidenceKind.DELIVERY_CONFIRMED, CUSTOMER, SHIPMENT, NOW, True,
    order_id=ORDER, action_id=ACTION, reference=REFERENCE,
)
REFUND = Commitment(
    uid(40), uid(41), uid(42), CORRELATION, ACTION, REFERENCE, Action.REFUND, CUSTOMER, PAYMENT, None,
    ACCEPTED, NOW, NOW, 0,
)


def payment_response(*, capture=CAPTURE, authorization=AUTHORIZATION):
    return {
        "read_at": NOW.isoformat(),
        "payment": {"id": str(PAYMENT), "customer_id": str(CUSTOMER), "order_id": None, "status": "captured",
                    "amount": "19.20", "refund_status": "none", "has_refund_reference": False},
        "order": None,
        "capture": capture.as_record() if capture else None,
        "authorization": authorization.as_record() if authorization else None,
    }


async def use_repository(method, value, *, reply, rpc, status=200):
    requests = []

    async def handler(request):
        assert request.method == "POST"
        assert request.url.path == f"/rest/v1/rpc/{rpc}"
        requests.append(json.loads(request.content))
        return httpx.Response(status, content=json.dumps(reply), headers={"Content-Type": "application/json"})

    ref = "a" * 20
    database = Database(DatabaseConfig(f"https://{ref}.supabase.co", ref, "sb_secret_test"),
                        transport=httpx.MockTransport(handler))
    try:
        result = await getattr(BusinessEvidenceRepository(database), method)(value)
    finally:
        await database.aclose()
    return result, requests


def read_payment(reply):
    return asyncio.run(use_repository(
        "load_payment_snapshot", EVENT, reply=reply, rpc="read_business_subject",
    ))


def decide_payment(snapshot):
    return decide(ResolutionContext(
        uid(42), uid(41), EVENT, "investigating", None, PAYMENT, snapshot.evidence, True,
        NOW + timedelta(minutes=1), snapshot.terms,
    ), now=NOW, payment_grace=GRACE)


def test_payment_snapshot_supplies_atlas_and_nexus_from_one_rpc():
    snapshot, requests = read_payment(payment_response())
    assert requests == [{"p_customer_id": str(CUSTOMER), "p_payment_id": str(PAYMENT), "p_shipment_id": None}]
    assert snapshot.evidence.payment.captured_since == PAST
    assert evaluate(EVENT, snapshot.evidence, NOW, GRACE).outcome is Outcome.ACTIONABLE
    assert decide_payment(snapshot) == RefundPlan(PAYMENT, AMOUNT, "INR", NOW + timedelta(minutes=1))


def test_capture_and_authorization_are_independent_requirements():
    missing_capture, _ = read_payment(payment_response(capture=None, authorization=None))
    assert missing_capture.evidence.payment.captured_since is None
    assert missing_capture.terms.currency is None
    assert decide_payment(missing_capture) is PolicyStop.MISSING_EVIDENCE
    missing_authorization, _ = read_payment(payment_response(authorization=None))
    assert decide_payment(missing_authorization) is PolicyStop.REFUND_POLICY_UNSPECIFIED


def test_missing_subject_and_wrong_customer_fail_closed():
    missing, _ = read_payment(None)
    assert missing is None
    reply = payment_response()
    reply["payment"]["customer_id"] = str(uid(99))
    with pytest.raises(EvidenceInvalid):
        read_payment(reply)


@pytest.mark.parametrize("authorization", [
    replace(AUTHORIZATION, customer_id=uid(99)),
    replace(AUTHORIZATION, subject_id=uid(99)),
    replace(AUTHORIZATION, amount=Decimal("19.21")),
    replace(AUTHORIZATION, currency="USD"),
    replace(AUTHORIZATION, occurred_at=PAST - timedelta(seconds=1)),
    replace(AUTHORIZATION, occurred_at=NOW + timedelta(seconds=1)),
])
def test_inconsistent_authorization_is_rejected(authorization):
    with pytest.raises(EvidenceInvalid):
        read_payment(payment_response(authorization=authorization))


@pytest.mark.parametrize("kind,proof", [(Action.REFUND, SETTLEMENT), (Action.LOGISTICS_TICKET, DELIVERY)])
def test_action_bound_completion_maps_to_sentinel(kind, proof):
    commitment = replace(REFUND, kind=kind, subject_id=proof.subject_id, order_id=proof.order_id)
    evidence, requests = asyncio.run(use_repository(
        "load_completion", commitment, reply=proof.as_record(), rpc="read_business_completion",
    ))
    assert requests == [{"p_action_id": str(ACTION)}]
    assert evidence.id == proof.id
    assert classify(commitment, evidence, NOW) is EvidenceState.COMPLETED


@pytest.mark.parametrize("proof", [
    replace(SETTLEMENT, action_id=uid(99)),
    replace(SETTLEMENT, reference=uid(99)),
    replace(SETTLEMENT, subject_id=uid(99)),
    replace(SETTLEMENT, customer_id=uid(99)),
    replace(SETTLEMENT, occurred_at=ACCEPTED - timedelta(seconds=1)),
    AUTHORIZATION,
])
def test_mismatched_proof_cannot_verify_completion(proof):
    with pytest.raises(EvidenceInvalid):
        asyncio.run(use_repository("load_completion", REFUND, reply=proof.as_record(), rpc="read_business_completion"))


def test_missing_completion_remains_unavailable():
    proof, _ = asyncio.run(use_repository("load_completion", REFUND, reply=None, rpc="read_business_completion"))
    assert classify(REFUND, proof, NOW) is EvidenceState.UNAVAILABLE


def test_accepted_refund_with_reference_remains_pending_until_settlement_proof():
    reply = {"status": "pending", "action_id": str(ACTION), "reference": str(REFERENCE),
             "customer_id": str(CUSTOMER), "subject_id": str(PAYMENT), "order_id": None}
    proof, _ = asyncio.run(use_repository(
        "load_completion", REFUND, reply=reply, rpc="read_business_completion",
    ))
    assert proof.reference == REFERENCE and proof.completed_at is None
    assert classify(REFUND, proof, NOW) is EvidenceState.PENDING
    with pytest.raises(EvidenceInvalid):
        asyncio.run(use_repository(
            "load_completion", REFUND, reply=reply | {"reference": str(uid(99))}, rpc="read_business_completion",
        ))


def test_atlas_shipment_lookup_binds_order_ownership():
    event = replace(EVENT, subject_id=SHIPMENT, issue_type=IssueType.DELAYED_DELIVERY)
    reply = {
        "order": {"id": str(ORDER), "customer_id": str(CUSTOMER)},
        "shipment": {"id": str(SHIPMENT), "order_id": str(ORDER), "status": "shipped",
                     "expected_delivery": PAST.isoformat(), "actual_delivery": None},
    }
    evidence, requests = asyncio.run(use_repository("load_evidence", event, reply=reply, rpc="read_business_subject"))
    assert requests == [{"p_customer_id": str(CUSTOMER), "p_payment_id": None, "p_shipment_id": str(SHIPMENT)}]
    assert evaluate(event, evidence, NOW, GRACE).outcome is Outcome.ACTIONABLE
    reply["order"]["customer_id"] = str(uid(99))
    with pytest.raises(EvidenceInvalid):
        asyncio.run(use_repository("load_evidence", event, reply=reply, rpc="read_business_subject"))


@pytest.mark.parametrize("updates", [
    {"synthetic": False}, {"amount": Decimal("19.201")}, {"amount": float("19.20")}, {"currency": None},
    {"occurred_at": NOW.replace(tzinfo=None)}, {"action_id": None}, {"reference": None},
])
def test_invalid_evidence_fails_before_transport(updates):
    with pytest.raises(EvidenceInvalid):
        replace(SETTLEMENT, **updates)


def test_record_uses_stable_id_and_exact_content_for_replay():
    def submit():
        return asyncio.run(use_repository(
            "record", CAPTURE, reply=str(CAPTURE.id), rpc="record_business_evidence",
        ))
    first, replay = submit(), submit()
    assert first == replay == (CAPTURE.id, [{"p_evidence": CAPTURE.as_record()}])
    assert first[1][0]["p_evidence"]["amount"] == "19.20"


def test_record_preserves_database_conflict_and_rejects_wrong_receipt():
    with pytest.raises(BusinessEvidenceConflict):
        asyncio.run(use_repository("record", CAPTURE, reply={}, rpc="record_business_evidence", status=409))
    with pytest.raises(EvidenceInvalid):
        asyncio.run(use_repository("record", CAPTURE, reply=str(uid(99)), rpc="record_business_evidence"))


def test_rpc_failure_does_not_fabricate_evidence():
    with pytest.raises(DatabaseUnavailable) as error:
        asyncio.run(use_repository("load_completion", REFUND, reply={"message": "upstream details"},
                                   rpc="read_business_completion", status=500))
    assert "upstream details" not in str(error.value)
