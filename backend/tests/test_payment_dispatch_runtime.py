"""Offline BAND and PostgREST transport doubles backed by a real disposable database."""

import asyncio
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import httpx
import pytest

from backend.band_dispatcher import AgentIdentity, DispatchState, open_dispatcher
from backend.business_persistence import BusinessDispatchScope
from backend.database import BusinessRPC, Database, DatabaseConfig
from backend.nexus import NexusScope
from backend.payment_dispatch_worker import PaymentOutboxRepository
from backend.tests.test_band_dispatcher import BandMock, KEY, RECEIPT, ROOM, SENDER, TARGET


def _sql(database, statement):
    result = subprocess.run(
        ["docker", "exec", "-i", "resolveai-pg17-test", "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
         "-U", "postgres", "-d", database],
        input=statement, text=True, encoding="utf-8", capture_output=True, timeout=15,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def _literal(value):
    if value is None:
        return "NULL"
    if type(value) is bool:
        return "TRUE" if value else "FALSE"
    return "'" + str(value).replace("'", "''") + "'"


def test_dispatch_persists_real_database_receipt_and_serializes_concurrent_claims():
    database = os.getenv("RESOLVEAI_RUNTIME_TEST_DB")
    if not database:
        pytest.skip("Set RESOLVEAI_RUNTIME_TEST_DB to an initialized disposable integration database")
    assert re.fullmatch(r"resolveai_evidence_payment_contract_[a-f0-9]+", database)
    deployment = "synthetic-dispatch-" + uuid4().hex
    authority = "offline-" + uuid4().hex
    event, commitment, case = uuid4(), uuid4(), uuid4()
    slot = "2026-01-01T00:00:00.000000Z"
    body = {
        "message_type": "FOLLOWUP_DUE", "case_id": str(case), "correlation_id": str(event),
        "sender": "dispatcher", "recipient": "sentinel",
        "payload": {"commitment_id": str(commitment), "scheduled_for": slot},
    }
    source = json.dumps({"commitment_id": str(commitment), "scheduled_for": slot})
    enqueue = (event, deployment, authority, ROOM, SENDER, TARGET, "FOLLOWUP_DUE", source,
               f"followup:{commitment}:1767225600.000000", None, json.dumps(body))
    _sql(database, f"SELECT private.enqueue_band_event({','.join(map(_literal, enqueue))});")
    scope = BusinessDispatchScope(deployment, authority, NexusScope(ROOM, uuid4(), uuid4()), TARGET)
    allowed = {rpc.value for rpc in (BusinessRPC.OUTBOX_CLAIM, BusinessRPC.OUTBOX_BEGIN, BusinessRPC.OUTBOX_FINISH)}

    async def postgres(request):
        # Test-only transport translation. The client still exercises its typed HTTP RPC adapter.
        function = request.url.path.rsplit("/", 1)[-1]
        assert request.method == "POST" and function in allowed
        arguments = json.loads(request.content)
        assert all(re.fullmatch(r"p_[a-z_]+", key) for key in arguments)
        mapped = ",".join(f"{key}=>{_literal(value)}" for key, value in arguments.items())
        output = await asyncio.to_thread(_sql, database,
            f"SET ROLE service_role; SELECT coalesce(to_jsonb(public.{function}({mapped})),'null'::jsonb);")
        return httpx.Response(200, content=output, headers={"Content-Type": "application/json"})

    # Prove PostgreSQL allows exactly one claim across independent sessions.
    args = ",".join(map(_literal, (deployment, authority, ROOM, False)))
    sql = f"SET ROLE service_role; SELECT coalesce(public.payment_outbox_claim({args}),'null'::jsonb);"
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [json.loads(value) for value in pool.map(lambda _: _sql(database, sql), range(2))]
    assert sum(claim is not None for claim in claims) == 1
    _sql(database, f"UPDATE private.integration_band_routes SET send_expires=clock_timestamp()-interval '1 second' "
         f"WHERE event_id='{event}';")

    async def run():
        config = DatabaseConfig("https://abcdefghijklmnopqrst.supabase.co", "abcdefghijklmnopqrst",
                                "sb_secret_" + "x" * 40)
        db = Database(config, transport=httpx.MockTransport(postgres))
        band = BandMock()
        try:
            repo = PaymentOutboxRepository(db, scope)
            async with open_dispatcher(repo, ROOM, {"dispatcher": SENDER, "sentinel": TARGET},
                                       {"dispatcher": AgentIdentity(SENDER, KEY)},
                                       transport=httpx.MockTransport(band)) as dispatcher:
                result = await dispatcher.dispatch_next()
                assert result.state is DispatchState.SENT and result.receipt_id == RECEIPT
                assert await dispatcher.dispatch_next() is None
            assert len(band.posts) == 1
        finally:
            await db.aclose()

    asyncio.run(run())
    expected = (deployment, authority, ROOM, SENDER, TARGET, RECEIPT, "FOLLOWUP_DUE", json.dumps(body))
    arguments = ",".join(map(_literal, expected))
    assert UUID(_sql(database, f"SELECT private.integration_sent_band_event({arguments});")) == event
