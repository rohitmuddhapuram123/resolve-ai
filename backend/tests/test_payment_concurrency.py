"""Cross-session settlement and closure checks against disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re

import pytest

from backend.tests.test_payment_dispatch_runtime import _literal, _sql


def test_legacy_settlement_replay_and_both_closure_entry_points():
    database = os.getenv("RESOLVEAI_CONCURRENCY_TEST_DB")
    if not database:
        pytest.skip("Requires a fresh disposable concurrency database")
    assert re.fullmatch(r"resolveai_evidence_payment_contract_[a-f0-9]+", database)
    fixture = Path("database/integration/check_payment_workflow.sql").read_text(encoding="utf-8")
    marker = "    PERFORM public.admit_payment_lifecycle_delivery(scope,verified_receipt,sentinel,atlas,body);"
    assert fixture.count(marker) == 1
    before_closure, _ = fixture.split(marker)
    # Commit the explicit offline fixture up to VERIFIED admission so independent
    # PostgreSQL sessions can race. The database is dedicated to this test.
    _sql(database, before_closure + marker + "\nEND $$; COMMIT;")
    row = json.loads(_sql(database, """
        SELECT json_build_object('authority',d.authority,'receipt',d.receipt_id,'outbox',r.event_id,
            'case_id',d.body->>'case_id','proof',e.id,'fact',to_jsonb(e))
        FROM private.payment_lifecycle_deliveries d
        JOIN private.integration_band_routes r ON (r.authority,r.receipt_id)=(d.authority,d.receipt_id)
        JOIN public.business_evidence e ON e.id=(d.body->'payload'->>'evidence_id')::uuid
        WHERE d.body->>'message_type'='VERIFIED';
    """))
    authority, receipt, outbox, evidence = map(_literal, (
        row["authority"], row["receipt"], row["outbox"], row["proof"],
    ))
    fact = _literal(json.dumps(row["fact"]))
    queries = [
        f"SET ROLE service_role; SELECT public.record_business_evidence({fact}::jsonb);",
        f"SELECT private.apply_payment_lifecycle_delivery({authority},{receipt},{outbox},{evidence},'v1');",
        f"SELECT private.integration_apply_delivery({authority},{receipt},'v1');",
    ]
    with ThreadPoolExecutor(max_workers=3) as pool:
        evidence_result, legacy_result, provisional_result = pool.map(
            lambda query: _sql(database, "SET lock_timeout='5s'; " + query), queries,
        )
    assert evidence_result == row["proof"]
    assert json.loads(legacy_result) == json.loads(provisional_result) == {
        "state": "closed", "entity_id": row["case_id"],
    }
    case = _literal(row["case_id"])
    assert _sql(database, f"""
        SELECT (SELECT count(*) FROM private.payment_closures WHERE case_id={case}),
               (SELECT count(*) FROM public.agent_logs WHERE case_id={case} AND event_type='verified_payment_closure'),
               (SELECT count(*) FROM private.payment_outcome_jobs WHERE case_id={case});
    """) == "1|1|1"
