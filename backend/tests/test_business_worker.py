"""Offline checks for worker admission, readiness and role isolation."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from band.core import PlatformMessage
from band.core.exceptions import InputNotAccepted

from backend import business_worker as worker
from backend.atlas import IssueType, NexusMessage, NextAction, Priority
from backend.band_handshake import ConfigError, serve
from backend.database import BusinessRPC, Database, DatabaseUnavailable
from backend.dispatch_identity import investigation_dispatch_id, resolution_dispatch_id
from backend.memory import RetainState, SMOKE_TEST_BANK
from backend.nexus import Outbound


ROOM, ATLAS, NEXUS, SENTINEL, DISPATCHER, CASE, WORKFLOW, ACTION, REFERENCE, COMMITMENT = (
    uuid4() for _ in range(10)
)
NOW = datetime(2026, 12, 17, tzinfo=UTC)
VALUES = {
    "RESOLVEAI_DEPLOYMENT_ID": "offline",
    "RESOLVEAI_BAND_AUTHORITY": "offline",
    "BAND_BUSINESS_ROOM_ID": str(ROOM),
    "BAND_ATLAS_AGENT_ID": str(ATLAS),
    "BAND_NEXUS_AGENT_ID": str(NEXUS),
    "BAND_SENTINEL_AGENT_ID": str(SENTINEL),
    "BAND_DISPATCHER_AGENT_ID": str(DISPATCHER),
    "SUPABASE_PROJECT_REF": "a" * 20,
    "SUPABASE_URL": f"https://{'a' * 20}.supabase.co",
    "SUPABASE_SERVICE_ROLE_KEY": "sb_secret_test",
}


def config(role, mode=worker.WorkerMode.ADMISSION, **overrides):
    return worker.parse_worker_config(role, mode, VALUES | {f"BAND_{role.upper()}_API_KEY": "synthetic"} | overrides)


def wire_for(role):
    if role is worker.WorkerRole.NEXUS:
        return NexusMessage(CASE, WORKFLOW, IssueType.PAYMENT_MISMATCH, Priority.HIGH,
                            "Captured payment has no associated order after the grace period.",
                            NextAction.CHECK_RECONCILIATION, investigation_dispatch_id("synthetic")).encode()
    if role is worker.WorkerRole.ATLAS:
        return Outbound("RESOLUTION_RESULT", CASE, WORKFLOW, "atlas", {
            "status": "denied", "reason": "refund_denied",
        }, resolution_dispatch_id(uuid4())).encode()
    return Outbound("MONITOR_COMMITMENT", CASE, WORKFLOW, "sentinel", {
        "action_id": str(ACTION), "reference": str(REFERENCE), "action_type": "simulated_refund",
        "promised_action": "verify_refund_settlement", "responsible_party": "sentinel", "due_at": NOW.isoformat(),
        "next_check_at": NOW.isoformat(), "status": "pending",
    }).encode()


def message(role, **changes):
    actual = config(role)
    sender = ATLAS if role is worker.WorkerRole.NEXUS else NEXUS
    return PlatformMessage(**(dict(
        id=str(uuid4()), room_id=str(ROOM), content=wire_for(role), sender_id=str(sender), sender_type="Agent",
        sender_name=None, message_type="text", created_at=NOW,
        metadata={"mentions": [{"id": actual.agent_id, "kind": "mention"}]},
    ) | changes))


def tools_for_turn():
    return SimpleNamespace(no_reply=AsyncMock(), send_message=AsyncMock(side_effect=AssertionError("must use outbox")))


async def dispatch(adapter, msg, tools):
    await adapter.on_message(msg, tools, None, None, None, is_session_bootstrap=False, room_id=str(ROOM))


@pytest.mark.parametrize("role", list(worker.WorkerRole))
def test_role_uses_only_its_authenticated_admission_rpc(role):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(200, json="waiting_receipt" if role is worker.WorkerRole.NEXUS
                              else {"state": "waiting_receipt", "entity_id": None})

    async def run():
        c = config(role)
        db = Database(c.database, transport=httpx.MockTransport(handle))
        try:
            adapter, tools = worker.BusinessAdapter(c, db), tools_for_turn()
            assert adapter.open_admission()
            await dispatch(adapter, message(role), tools)
            await dispatch(adapter, message(role, sender_id=str(DISPATCHER)), tools)
            await dispatch(adapter, message(role, content=wire_for(role)[1:]), tools)
            await dispatch(adapter, message(role, room_id=str(uuid4())), tools)
            cross_role = worker.WorkerRole.ATLAS if role is not worker.WorkerRole.ATLAS else worker.WorkerRole.SENTINEL
            await dispatch(adapter, message(role, content=wire_for(cross_role)), tools)
            assert tools.no_reply.await_count == 5
            tools.send_message.assert_not_awaited()
        finally:
            await db.aclose()

    asyncio.run(run())
    operation = BusinessRPC.NEXUS_ADMIT if role is worker.WorkerRole.NEXUS else BusinessRPC.LIFECYCLE_ADMIT
    assert calls == [f"/rest/v1/rpc/{operation.value}"]


def test_sentinel_leaves_followup_unsettled_without_scheduler():
    async def run():
        adapter = worker.BusinessAdapter(config(worker.WorkerRole.SENTINEL), None)
        assert adapter.open_admission()
        tools = tools_for_turn()
        msg = message(worker.WorkerRole.SENTINEL, sender_id=str(DISPATCHER), content=json.dumps({
            "message_type": "FOLLOWUP_DUE", "case_id": str(CASE), "correlation_id": str(uuid4()),
            "sender": "dispatcher", "recipient": "sentinel",
            "payload": {"commitment_id": str(COMMITMENT), "scheduled_for": NOW.isoformat()},
        }))
        with pytest.raises(InputNotAccepted):
            await dispatch(adapter, msg, tools)
        tools.no_reply.assert_not_awaited()

    asyncio.run(run())


def test_database_failure_is_not_acknowledged_or_retried_inside_callback():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(503, text="synthetic upstream detail")

    async def run():
        c = config(worker.WorkerRole.NEXUS)
        db = Database(c.database, transport=httpx.MockTransport(handle))
        try:
            adapter, tools = worker.BusinessAdapter(c, db), tools_for_turn()
            adapter.open_admission()
            with pytest.raises(worker.WorkerPersistenceError, match="Durable admission was not confirmed"):
                await dispatch(adapter, message(worker.WorkerRole.NEXUS), tools)
            tools.no_reply.assert_not_awaited()
        finally:
            await db.aclose()

    asyncio.run(run())
    assert len(calls) == 1


def test_missing_rpc_discovery_blocks_listener_before_band(monkeypatch):
    monkeypatch.setattr(worker, "AsyncRestClient", Mock(side_effect=AssertionError("BAND must not be reached")))

    async def run():
        paths = []

        def handle(request):
            paths.append((request.method, request.url.path))
            return httpx.Response(200, json={"paths": {}})

        c = config(worker.WorkerRole.ATLAS)
        db = Database(c.database, transport=httpx.MockTransport(handle))
        try:
            with pytest.raises(DatabaseUnavailable):
                await worker.run_listener(c, db)
            assert paths == [("GET", "/rest/v1/")]
        finally:
            await db.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("matches", [True, False])
def test_listener_verifies_selected_identity_before_agent_start(monkeypatch, matches):
    started = AsyncMock(return_value=1)
    identity = AsyncMock(return_value=SimpleNamespace(data=SimpleNamespace(id=str(NEXUS if matches else ATLAS))))
    rest = Mock(return_value=SimpleNamespace(agent_api_identity=SimpleNamespace(get_agent_me=identity)))
    create = Mock(return_value=object())
    monkeypatch.setattr(worker, "AsyncRestClient", rest)
    monkeypatch.setattr(worker, "Agent", SimpleNamespace(create=create))
    monkeypatch.setattr(worker, "serve", started)

    async def run():
        c = config(worker.WorkerRole.NEXUS, BAND_ATLAS_API_KEY="unused-peer-key")

        def schema(request):
            assert request.method == "GET"
            return httpx.Response(200, json={"paths": {"/rpc/admit_nexus_payment_delivery": {"post": {}}}})

        db = Database(c.database, transport=httpx.MockTransport(schema))
        try:
            assert await worker.run_listener(c, db) == 1
        finally:
            await db.aclose()
        assert rest.call_args.kwargs["api_key"] == c.api_key

    asyncio.run(run())
    identity.assert_awaited_once_with(request_options={"max_retries": 0})
    assert started.await_count == create.call_count == int(matches)
    if matches:
        assert create.call_args.kwargs["agent_id"] == str(NEXUS)
        settings = create.call_args.kwargs["session_config"]
        assert settings.max_message_retries == 1 and not settings.report_turn_failures_to_room


def test_startup_deferral_and_cancellation_shutdown():
    async def run():
        c = config(worker.WorkerRole.ATLAS)
        adapter, tools = worker.BusinessAdapter(c, None), tools_for_turn()
        msg = message(worker.WorkerRole.ATLAS)
        with pytest.raises(InputNotAccepted) as deferred:
            await dispatch(adapter, msg, tools)
        entered = asyncio.Event()

        async def run_forever(*, install_signal_handlers):
            assert install_signal_handlers is False
            entered.set()
            await asyncio.Future()

        async def stop(*, timeout):
            assert timeout > 0
            with pytest.raises(InputNotAccepted):
                await dispatch(adapter, msg, tools)
            return True

        agent = SimpleNamespace(
            start=AsyncMock(), is_running=True, run_forever=run_forever, stop=stop,
            runtime=SimpleNamespace(link=SimpleNamespace(is_connected=True, is_room_subscribed=lambda room: room == str(ROOM))),
        )
        task = asyncio.create_task(serve(agent, adapter))
        await entered.wait()
        assert deferred.value.ready.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        tools.no_reply.assert_not_awaited()

    asyncio.run(run())


def test_memory_off_never_creates_database_or_hindsight_client(monkeypatch):
    c = config(worker.WorkerRole.ATLAS, worker.WorkerMode.RETAIN)
    constructor = Mock(side_effect=AssertionError("Disabled retention cannot connect"))
    monkeypatch.setattr(worker, "Database", constructor)
    monkeypatch.setattr(worker.MemoryAdapter, "for_cloud", constructor)
    assert asyncio.run(worker.run_job(c, worker.WorkerMode.RETAIN, CASE)) is RetainState.DISABLED
    constructor.assert_not_called()


def test_config_rejects_smoke_test_bank_wrong_role_and_local_event_extra_fields(tmp_path):
    with pytest.raises(ConfigError, match="HINDSIGHT_BUSINESS_BANK_ID"):
        config(worker.WorkerRole.ATLAS, worker.WorkerMode.RETAIN, RESOLVEAI_MEMORY_ENABLED="true",
               HINDSIGHT_BUSINESS_BANK_ID=SMOKE_TEST_BANK)
    with pytest.raises(ConfigError, match="atlas_job_requires_atlas_role"):
        config(worker.WorkerRole.NEXUS, worker.WorkerMode.RETAIN)
    path = tmp_path / "event.json"
    path.write_text(json.dumps({"event_key": "synthetic", "correlation_id": str(WORKFLOW),
                                "customer_id": str(uuid4()), "payment_id": str(uuid4())}))
    assert worker.read_payment_event(path).issue_type is IssueType.PAYMENT_MISMATCH
    path.write_text('{"event_key":"duplicate","event_key":"bad"}')
    with pytest.raises(ConfigError, match="invalid_trusted_investigation_file"):
        worker.read_payment_event(path)
