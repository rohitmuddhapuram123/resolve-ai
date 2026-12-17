import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest

from backend.band_dispatcher import AgentIdentity, DispatchResult, DispatchState, FinishOutcome, OutboxClaim, load_dispatcher_identity, open_dispatcher
from backend.band_handshake import REST_URL
from backend.dispatch_identity import DISPATCH_ID_ROUTES, dispatch_event_key, investigation_dispatch_id, resolution_dispatch_id


NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
ROOM, SENDER, TARGET, EVENT, CASE, COMMITMENT, FENCE, RECEIPT = map(UUID, [
    "10000000-0000-4000-8000-000000000001", "10000000-0000-4000-8000-000000000002",
    "10000000-0000-4000-8000-000000000003", "10000000-0000-4000-8000-000000000004",
    "10000000-0000-4000-8000-000000000005", "10000000-0000-4000-8000-000000000006",
    "10000000-0000-4000-8000-000000000007", "10000000-0000-4000-8000-000000000008",
])
BODY = {
    "message_type": "FOLLOWUP_DUE", "case_id": str(CASE), "correlation_id": str(EVENT),
    "sender": "dispatcher", "recipient": "sentinel",
    "payload": {"commitment_id": str(COMMITMENT), "scheduled_for": NOW.isoformat()},
}
CLAIM = OutboxClaim(
    EVENT, f"followup:{COMMITMENT}:{NOW.timestamp():.6f}", ROOM, json.dumps(BODY),
    FENCE, NOW + timedelta(seconds=30),
)
KEY = "synthetic-offline-only"


def test_dispatch_identity_sql_parity_vectors():
    assert str(investigation_dispatch_id("synthetic-payment")) == "9da3abf0-36d6-5005-9689-84ccde300235"
    assert str(investigation_dispatch_id("  Case/भुगतान-006  ")) == "0b48c263-4def-5cdf-b28c-54ba11d85a38"
    delivery = UUID("00000000-0000-0000-0000-000000000014")
    result_id = resolution_dispatch_id(delivery)
    assert str(result_id) == "79001d2c-5a52-5441-be10-af6206335279"
    assert dispatch_event_key("RESOLUTION_RESULT", result_id) == (
        "band:RESOLUTION_RESULT:79001d2c-5a52-5441-be10-af6206335279"
    )


class Repo:
    def __init__(self, claim=CLAIM, *, allow_start=True, finish_outcome=FinishOutcome.PERSISTED):
        self.claim = claim
        self.allow_start = allow_start
        self.finish_outcome = finish_outcome
        self.started = claim.started_at
        self.results = []
        self.finish_attempts = []
        self.starts = 0

    async def claim_next(self, now):
        return self.claim if self.started is None else None

    async def begin_send(self, claim, now):
        self.starts += 1
        if not self.allow_start or self.started is not None:
            return False
        self.started = now
        return True

    async def claim_uncertain(self, now):
        return replace(self.claim, started_at=self.started) if self.started is not None else None

    async def finish(self, claim, result, now):
        self.finish_attempts.append((claim, result))
        if self.finish_outcome is FinishOutcome.PERSISTED:
            self.results.append(result)
        return self.finish_outcome


def context_row(*, identifier=RECEIPT, sender=SENDER, body=BODY):
    return {
        "id": str(identifier), "chat_room_id": str(ROOM), "message_type": "text",
        "sender_id": str(sender), "sender_type": "Agent", "inserted_at": NOW.isoformat(),
        "content": f"@[[{TARGET}]] " + json.dumps(body, separators=(",", ":")),
        "metadata": {"mentions": [{"id": str(TARGET), "kind": "mention"}]},
    }


class BandMock:
    def __init__(self, *, code=200, authenticated=SENDER, recipient=TARGET, pages=None):
        self.code, self.authenticated, self.recipient = code, authenticated, recipient
        self.pages = list(pages or [])
        self.posts, self.gets = [], []

    async def __call__(self, request):
        assert str(request.url).startswith(REST_URL + "/")
        assert request.headers["x-api-key"] == KEY
        if request.method == "GET":
            self.gets.append(request.url.path)
            if request.url.path.endswith("/me"):
                return httpx.Response(200, json={"data": {
                    "id": str(self.authenticated), "name": "Synthetic", "handle": "test/dispatcher",
                    "feature_flags": {}, "owner_uuid": str(SENDER),
                    "inserted_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
                }})
            assert request.url.path == f"/api/v1/agent/chats/{ROOM}/context"
            rows, more, cursor = self.pages.pop(0)
            return httpx.Response(200, json={
                "data": rows, "metadata": {"has_more": more, "next_cursor": cursor, "limit": 100},
            })
        assert request.method == "POST" and request.url.path == f"/api/v1/agent/chats/{ROOM}/messages"
        self.posts.append(json.loads(request.content)["message"])
        if self.code == 0:
            raise httpx.ReadTimeout("synthetic lost acknowledgement")
        if self.code != 200:
            return httpx.Response(self.code, headers={"Location": "https://unsafe.invalid/"}, json={})
        return httpx.Response(200, json={"data": {
            "success": True, "id": str(RECEIPT), "recipients": [{"id": str(self.recipient), "handle": "test/sentinel"}],
        }})


def run(repo, mock, *, reconcile=False, twice=False, role="dispatcher", target="sentinel"):
    async def work():
        async with open_dispatcher(
            repo, ROOM, {role: SENDER, target: TARGET}, {role: AgentIdentity(SENDER, KEY)},
            transport=httpx.MockTransport(mock), clock=lambda: NOW,
        ) as dispatcher:
            if twice:
                return await asyncio.gather(dispatcher.dispatch_next(), dispatcher.dispatch_next())
            if reconcile:
                return await dispatcher.reconcile_next()
            return await dispatcher.dispatch_next()
    return asyncio.run(work())


def test_published_followup_envelope_uses_exact_recipient_and_validated_receipt():
    repo, band = Repo(), BandMock()
    result = run(repo, band)
    assert result.state is DispatchState.SENT and result.receipt_id == RECEIPT
    assert repo.results == [result] and repo.starts == 1
    [message] = band.posts
    assert json.loads(message["content"]) == BODY
    assert message["mentions"] == [{"id": str(TARGET), "kind": "mention"}]
    assert "fence" not in message and str(FENCE) not in message["content"]


@pytest.mark.parametrize("code", [0, 307, 500])
def test_ambiguous_post_never_retries_or_follows_redirect(code):
    repo, band = Repo(), BandMock(code=code)
    assert run(repo, band).state is DispatchState.UNCERTAIN
    assert run(repo, band) is None
    assert len(band.posts) == 1


def test_receipt_with_wrong_recipient_is_uncertain():
    band = BandMock(recipient=SENDER)
    assert run(Repo(), band).state is DispatchState.UNCERTAIN
    assert len(band.posts) == 1


def test_mismatched_sender_never_enters_send_boundary():
    repo, band = Repo(), BandMock(authenticated=TARGET)
    assert run(repo, band).state is DispatchState.UNAVAILABLE
    assert not band.posts and not repo.starts


@pytest.mark.parametrize("claim", [
    replace(CLAIM, content=json.dumps(BODY | {"sender": "nexus"})),
    replace(CLAIM, content=json.dumps(BODY | {"correlation_id": str(CASE)})),
    replace(CLAIM, content=json.dumps(BODY | {"dispatch_id": str(investigation_dispatch_id("source"))})),
    replace(CLAIM, content=json.dumps(BODY | {"payload": BODY["payload"] | {"token": "unapproved"}})),
    replace(CLAIM, event_key=f"followup:{COMMITMENT}:0.000000"),
    replace(CLAIM, room_id=TARGET),
])
def test_invalid_outbox_row_has_no_band_requests(claim):
    repo, band = Repo(claim), BandMock()
    assert run(repo, band).state is DispatchState.INVALID
    assert not band.posts and not band.gets and not repo.starts


def test_expired_or_lost_fence_prevents_send():
    band = BandMock()
    assert run(Repo(replace(CLAIM, expires_at=NOW)), band).state is DispatchState.STALE
    assert not band.gets
    assert run(Repo(allow_start=False), band).state is DispatchState.STALE
    assert not band.posts


def test_concurrent_claims_only_post_once():
    repo, band = Repo(), BandMock()
    results = run(repo, band, twice=True)
    assert sum(r is not None and r.state is DispatchState.SENT for r in results) == 1
    assert len(band.posts) == 1


@pytest.mark.parametrize(("kind", "sender", "recipient", "payload"), [
    ("INVESTIGATE_CASE", "atlas", "nexus", {
        "issue_type": "payment_mismatch", "priority": "high",
        "evidence_summary": "Captured payment has no associated order after the grace period.",
        "proposed_next_action": "verify_payment_and_check_reconciliation_eligibility",
    }),
    ("RESOLUTION_RESULT", "nexus", "atlas", {
        "status": "awaiting_verification", "reason": "simulated_action_accepted",
        "action_type": "simulated_refund", "action_id": str(FENCE),
    }),
    ("MONITOR_COMMITMENT", "nexus", "sentinel", {
        "action_id": str(FENCE), "reference": str(RECEIPT), "action_type": "simulated_refund",
        "promised_action": "verify_refund_settlement", "responsible_party": "sentinel",
        "status": "pending", "due_at": NOW.isoformat(), "next_check_at": NOW.isoformat(),
    }),
    ("VERIFIED", "sentinel", "atlas", {
        "action_id": str(FENCE), "commitment_id": str(COMMITMENT), "evidence_id": str(RECEIPT),
        "resolution": "refund_settled", "closure_key": f"atlas:close_verified:{CASE}",
        "completed_at": NOW.isoformat(),
    }),
    ("ESCALATED", "sentinel", "atlas", {
        "action_id": str(FENCE), "commitment_id": str(COMMITMENT), "reason": "unavailable",
    }),
])
def test_routes_business_envelopes(kind, sender, recipient, payload):
    body = BODY | {"message_type": kind, "sender": sender, "recipient": recipient, "payload": payload}
    if kind == "INVESTIGATE_CASE":
        body["dispatch_id"] = str(investigation_dispatch_id("source"))
    elif kind == "RESOLUTION_RESULT":
        body["dispatch_id"] = str(resolution_dispatch_id(EVENT))
    repo, band = Repo(business_claim(body)), BandMock()
    assert run(repo, band, role=sender, target=recipient).state is DispatchState.SENT
    assert json.loads(band.posts[0]["content"]) == body


@pytest.mark.parametrize(("pages", "expected"), [
    ([([], True, "cursor-2"), ([context_row()], False, None)], DispatchState.SENT),
    ([([], False, None)], DispatchState.UNCERTAIN),
    ([([context_row(sender=TARGET)], False, None)], DispatchState.UNCERTAIN),
    ([([context_row(), context_row(identifier=CASE)], False, None)], DispatchState.UNCERTAIN),
    ([([context_row()], True, "a"), ([], True, "b"), ([], True, "c")], DispatchState.UNCERTAIN),
])
def test_reconciliation_requires_unique_match_in_complete_bounded_context(pages, expected):
    repo = Repo(replace(CLAIM, started_at=NOW))
    band = BandMock(pages=pages)
    result = run(repo, band, reconcile=True)
    assert result.state is expected
    assert result.receipt_id == (RECEIPT if expected is DispatchState.SENT else None)
    assert not band.posts and not repo.starts


def business_claim(body, **changes):
    kind = body["message_type"]
    key = dispatch_event_key(kind, UUID(body["dispatch_id"])) if kind in DISPATCH_ID_ROUTES else "domain-event"
    return replace(CLAIM, **({"event_key": key, "content": json.dumps(body)} | changes))


def resolution_body(payload, *, delivery_id=EVENT):
    return BODY | {
        "message_type": "RESOLUTION_RESULT", "sender": "nexus", "recipient": "atlas", "payload": payload,
        "dispatch_id": str(resolution_dispatch_id(delivery_id)),
    }


@pytest.mark.parametrize("payload", [
    {"status": "awaiting_verification", "reason": "refund_denied"},
    {"status": "awaiting_verification", "reason": "simulated_action_accepted"},
    {"status": "awaiting_verification", "reason": "simulated_action_accepted", "action_type": "simulated_refund"},
    {"status": "awaiting_verification", "reason": "simulated_action_accepted", "action_id": str(FENCE)},
    {"status": "awaiting_verification", "reason": "simulated_action_accepted",
     "action_type": "simulated_refund", "action_id": str(UUID(int=0))},
    {"status": "escalated", "reason": "refund_denied"},
    {"status": "escalated", "reason": "simulated_action_rejected"},
    {"status": "uncertain", "reason": "reconcile_before_retry"},
    {"status": "denied", "reason": "refund_denied", "action_type": "simulated_refund", "action_id": str(FENCE)},
    {"status": "escalated", "reason": "stale_evidence", "action_type": "simulated_refund", "action_id": str(FENCE)},
])
def test_invalid_resolution_combinations_are_rejected_without_network(payload):
    repo = Repo(business_claim(resolution_body(payload)))
    band = BandMock()
    result = run(repo, band, role="nexus", target="atlas")
    assert result.state is DispatchState.INVALID
    assert not band.gets and not band.posts and not repo.starts


@pytest.mark.parametrize(("status", "reason", "action_type"), [
    ("denied", "no_active_issue", None),
    ("denied", "case_not_eligible", None),
    ("denied", "simulation_not_authorized", None),
    ("denied", "refund_already_started", None),
    ("denied", "invalid_amount_or_currency", None),
    ("denied", "refund_denied", None),
    ("escalated", "missing_evidence", None),
    ("escalated", "inconsistent_evidence", None),
    ("escalated", "unconfirmed_refund_state", None),
    ("escalated", "refund_policy_unspecified", None),
    ("escalated", "followup_unspecified", None),
    ("escalated", "reconciliation_required", None),
    ("escalated", "stale_evidence", None),
    ("awaiting_verification", "simulated_action_accepted", "simulated_refund"),
    ("awaiting_verification", "simulated_action_accepted", "simulated_logistics_ticket"),
    ("escalated", "simulated_action_rejected", "simulated_refund"),
    ("escalated", "simulated_action_rejected", "simulated_logistics_ticket"),
    ("uncertain", "reconcile_before_retry", "simulated_refund"),
    ("uncertain", "reconcile_before_retry", "simulated_logistics_ticket"),
])
def test_existing_nexus_resolution_outcomes_preserve_the_wire_payload(status, reason, action_type):
    payload = {"status": status, "reason": reason}
    if action_type is not None:
        payload.update(action_type=action_type, action_id=str(FENCE))
    body = resolution_body(payload)
    repo, band = Repo(business_claim(body)), BandMock()
    result = run(repo, band, role="nexus", target="atlas")
    assert result.state is DispatchState.SENT
    assert json.loads(band.posts[0]["content"]) == body


def test_distinct_resolution_events_cannot_both_own_one_band_receipt():
    payload = {"status": "denied", "reason": "refund_denied"}
    body = resolution_body(payload)
    other = resolution_body(payload, delivery_id=CASE)
    assert other == body | {"dispatch_id": other["dispatch_id"]}
    assert body["dispatch_id"] != other["dispatch_id"]
    first = business_claim(body, started_at=NOW)
    second = business_claim(other, event_id=UUID(int=123), started_at=NOW)
    for claim, expected in (
        (first, DispatchResult(DispatchState.SENT, RECEIPT)),
        (second, DispatchResult(DispatchState.UNCERTAIN)),
    ):
        repo = Repo(claim)
        band = BandMock(pages=[([context_row(body=body)], False, None)])
        assert run(repo, band, reconcile=True, role="nexus", target="atlas") == expected
        assert not band.posts
        assert repo.results == [expected]


def test_lost_resolution_acknowledgement_reconciles_original_identity_without_resending():
    body = resolution_body({"status": "denied", "reason": "refund_denied"})
    repo = Repo(business_claim(body))
    band = BandMock(code=0)
    assert run(repo, band, role="nexus", target="atlas") == DispatchResult(DispatchState.UNCERTAIN)
    assert json.loads(band.posts[0]["content"]) == body
    assert run(repo, band, role="nexus", target="atlas") is None
    recovered = BandMock(pages=[([context_row(body=body)], False, None)])
    assert run(repo, recovered, reconcile=True, role="nexus", target="atlas") == DispatchResult(
        DispatchState.SENT, RECEIPT,
    )
    assert repo.started == NOW and repo.starts == len(band.posts) == 1
    assert not recovered.posts


@pytest.mark.parametrize("value", [None, "invalid", str(EVENT), "wrong-source", "uppercase"])
def test_invalid_or_mismatched_resolution_dispatch_id_is_rejected_without_network(value):
    body = resolution_body({"status": "denied", "reason": "refund_denied"})
    claim = business_claim(body)
    if value is None:
        body.pop("dispatch_id")
    elif value == "wrong-source":
        body["dispatch_id"] = str(resolution_dispatch_id(CASE))
    elif value == "uppercase":
        body["dispatch_id"] = body["dispatch_id"].upper()
    else:
        body["dispatch_id"] = value
    repo, band = Repo(replace(claim, content=json.dumps(body))), BandMock()
    assert run(repo, band, role="nexus", target="atlas").state is DispatchState.INVALID
    assert not band.gets and not band.posts and not repo.starts


@pytest.mark.parametrize("reconcile", [False, True])
def test_receipt_conflict_stays_uncertain_without_a_second_write_or_send(reconcile):
    body = resolution_body({"status": "denied", "reason": "refund_denied"})
    claim = business_claim(body, started_at=NOW if reconcile else None)
    repo = Repo(claim, finish_outcome=FinishOutcome.RECEIPT_CONFLICT)
    band = BandMock(pages=[([context_row(body=body)], False, None)])
    outcome = run(repo, band, reconcile=reconcile, role="nexus", target="atlas")
    assert outcome == DispatchResult(DispatchState.UNCERTAIN)
    assert not repo.results
    assert repo.finish_attempts == [(claim, DispatchResult(DispatchState.SENT, RECEIPT))]
    assert run(repo, band, role="nexus", target="atlas") is None
    assert len(band.posts) == (0 if reconcile else 1)


def test_reconciliation_does_not_persist_receipt_with_stale_fence():
    body = resolution_body({"status": "denied", "reason": "refund_denied"})
    claim = business_claim(body, started_at=NOW)
    repo = Repo(claim, finish_outcome=FinishOutcome.STALE)
    band = BandMock(pages=[([context_row(body=body)], False, None)])
    assert run(repo, band, reconcile=True, role="nexus", target="atlas") == DispatchResult(DispatchState.STALE)
    assert repo.finish_attempts == [(claim, DispatchResult(DispatchState.SENT, RECEIPT))]
    assert not repo.results and not band.posts


def test_interrupted_attempt_is_not_posted_even_if_repository_misclaims_it():
    class MisclaimingRepo(Repo):
        async def claim_next(self, now):
            return self.claim

    repo = MisclaimingRepo(replace(CLAIM, started_at=NOW))
    band = BandMock()
    assert run(repo, band).state is DispatchState.STALE
    assert not band.gets and not band.posts and not repo.starts


def test_dispatcher_identity_loads_secret_with_environment_precedence(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text(
        f"BAND_DISPATCHER_AGENT_ID={SENDER}\nBAND_DISPATCHER_API_KEY={KEY}\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("BAND_DISPATCHER_AGENT_ID", raising=False)
    monkeypatch.delenv("BAND_DISPATCHER_API_KEY", raising=False)
    participants = {"dispatcher": SENDER, "sentinel": TARGET}
    identity = load_dispatcher_identity(ROOM, participants, env_file=env_path)
    assert identity == AgentIdentity(SENDER, KEY)
    assert KEY not in repr(identity)
    monkeypatch.setenv("BAND_DISPATCHER_API_KEY", "")
    with pytest.raises(ValueError, match="BAND_DISPATCHER_API_KEY"):
        load_dispatcher_identity(ROOM, participants, env_file=env_path)
    with pytest.raises(ValueError, match="distinct"):
        load_dispatcher_identity(ROOM, {"dispatcher": SENDER, "sentinel": SENDER}, env_file=env_path)
