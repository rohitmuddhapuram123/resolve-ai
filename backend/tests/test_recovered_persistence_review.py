"""PostgreSQL review checks for the recovered persistence candidate."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
from threading import Barrier
import time
from uuid import uuid4

import pytest

from backend.tests.test_payment_dispatch_runtime import _literal, _sql


@pytest.fixture
def recovered_db():
    database = os.getenv("RESOLVEAI_RECOVERED_REVIEW_DB")
    if not database:
        pytest.skip("Requires a freshly prepared disposable recovered database")
    assert re.fullmatch(r"resolveai_handoff_[a-f0-9]+", database)
    return database


LIFECYCLE = Path("database/integration/check_recovered_payment_runtime.sql")


def _fixture_parts():
    source = LIFECYCLE.read_text(encoding="utf-8")
    setup, tail = source.split("SELECT pg_temp.stage_recovered_payment('synthetic-payment');", 1)
    lifecycle = tail.split("FROM recovered_fixture_state;", 1)[1]
    return setup, lifecycle


def _make_due():
    # Synthetic clock adjustment. Keep eligibility after action acceptance.
    return """
    SELECT pg_sleep(0.05);
    UPDATE public.commitments c SET next_check_at=clock_timestamp()-interval '1 millisecond'
    FROM recovered_fixture_state f WHERE c.id=(f.snapshot->>'commitment')::uuid;
    UPDATE recovered_fixture_state f SET snapshot=jsonb_set(snapshot,'{slot}',to_jsonb(c.next_check_at))
    FROM public.commitments c WHERE c.id=(f.snapshot->>'commitment')::uuid;
    """


def _concurrently(database, queries):
    barrier = Barrier(len(queries))

    def run(query):
        barrier.wait(timeout=5)
        return _sql(database, "SET lock_timeout='5s'; SET statement_timeout='8s'; " + query)

    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        return list(pool.map(run, queries))


def test_worker_privileges_and_inherited_role_escalation(recovered_db):
    output = _sql(recovered_db, """
    BEGIN;
    SELECT private.assert_recovered_worker_privileges();
    DO $$
    BEGIN
        BEGIN
            CREATE FUNCTION public.payment_worker_step() RETURNS int LANGUAGE sql AS 'SELECT 0';
            PERFORM private.assert_recovered_worker_privileges();
            RAISE EXCEPTION 'PUBLIC EXECUTE on a new overload escaped the audit';
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        BEGIN
            CREATE ROLE synthetic_review_inherit NOLOGIN;
            GRANT synthetic_review_inherit TO authenticated WITH INHERIT TRUE, SET FALSE;
            GRANT EXECUTE ON FUNCTION public.claim_band_outbox(timestamptz) TO synthetic_review_inherit;
            IF NOT has_function_privilege('authenticated','public.claim_band_outbox(timestamptz)','EXECUTE') THEN
                RAISE EXCEPTION 'Inherited grant test failed to establish access';
            END IF;
            PERFORM private.assert_recovered_worker_privileges();
            RAISE EXCEPTION 'Inherited grant escaped the audit';
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        BEGIN
            CREATE ROLE synthetic_review_set NOLOGIN;
            GRANT synthetic_review_set TO service_role WITH INHERIT FALSE, SET TRUE;
            GRANT EXECUTE ON FUNCTION private.lookup_band_receipt(text,text,uuid,uuid,uuid,uuid,text,uuid,text)
                TO synthetic_review_set;
            IF NOT pg_has_role('service_role','synthetic_review_set','SET') THEN
                RAISE EXCEPTION 'SET ROLE grant test failed to establish access';
            END IF;
            PERFORM private.assert_recovered_worker_privileges();
            RAISE EXCEPTION 'SET ROLE private helper access escaped the audit';
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
    END $$;
    SET LOCAL ROLE service_role;
    DO $$
    BEGIN
        BEGIN
            PERFORM public.record_unresolved_followup(gen_random_uuid(),gen_random_uuid());
            RAISE EXCEPTION 'Service role reached the legacy case-first finish';
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        BEGIN
            PERFORM public.begin_followup(gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),now());
            RAISE EXCEPTION 'Service role reached the legacy overload';
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
    END $$;
    RESET ROLE;
    SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='private';
    ROLLBACK;
    """)
    assert int(output.strip()) > 0


def test_two_expired_reservations_recover_in_inbox_order(recovered_db):
    setup, _ = _fixture_parts()
    _sql(recovered_db, setup + """
    SELECT pg_temp.stage_recovered_payment('synthetic-expired-first');
    SELECT pg_temp.stage_recovered_payment('synthetic-expired-second');
    """ + _make_due() + """
    DO $$
    DECLARE
        s jsonb:=(SELECT snapshot FROM recovered_fixture_state LIMIT 1);
        scope jsonb:=s->'scope';
        dispatcher uuid:=(s->>'dispatcher')::uuid;
        due_row record; claim record; reservation uuid; receipt uuid;
        first_id uuid; second_id uuid; iteration int:=0;
    BEGIN
        FOR due_row IN SELECT c.* FROM public.commitments c ORDER BY c.next_check_at,c.id LOOP
            IF public.payment_worker_step(scope,'scheduler',dispatcher)->>'state'
                   IS DISTINCT FROM 'followup_reserved' THEN
                RAISE EXCEPTION 'Candidate did not reserve both follow-ups';
            END IF;
            SELECT followup_event_id INTO STRICT reservation FROM public.commitments WHERE id=due_row.id;
            receipt:=gen_random_uuid();
            PERFORM public.payment_followup_admit(scope,receipt,dispatcher,reservation,due_row.id,
                due_row.case_id,due_row.next_check_at);
            PERFORM pg_temp.send_fixture('FOLLOWUP_DUE',receipt);
            SELECT * INTO STRICT claim FROM public.begin_followup(due_row.id,due_row.case_id,reservation,
                due_row.next_check_at,(s->>'room')::uuid,receipt);
            iteration:=iteration+1;
            IF iteration=1 THEN first_id:=due_row.id; ELSE second_id:=due_row.id; END IF;
            -- Opposite order: scheduler lease scan sees the second slot first.
            UPDATE public.commitments SET lease_until=clock_timestamp()-make_interval(secs=>iteration * 10)
            WHERE id=due_row.id;
        END LOOP;
        IF first_id IS NULL OR second_id IS NULL THEN RAISE EXCEPTION 'Expected two expired reservations'; END IF;
        IF public.payment_worker_step(scope,'sentinel',dispatcher)->>'state' IS DISTINCT FROM 'waiting' THEN
            RAISE EXCEPTION 'First inbox reservation starved';
        END IF;
        IF NOT EXISTS (SELECT FROM private.integration_followup_inbox
              WHERE commitment_id=first_id AND finished_at IS NOT NULL)
           OR NOT EXISTS (SELECT FROM private.integration_followup_inbox
              WHERE commitment_id=second_id AND finished_at IS NULL) THEN
            RAISE EXCEPTION 'Recovery consumed the wrong reservation';
        END IF;
        IF public.payment_worker_step(scope,'sentinel',dispatcher)->>'state' IS DISTINCT FROM 'waiting' THEN
            RAISE EXCEPTION 'Second inbox reservation did not recover';
        END IF;
        IF NOT EXISTS (SELECT FROM private.integration_followup_inbox
               WHERE commitment_id=second_id AND finished_at IS NOT NULL) THEN
            RAISE EXCEPTION 'Second inbox reservation did not finish';
        END IF;
        IF public.payment_worker_step(scope,'sentinel',dispatcher) IS NOT NULL THEN
            RAISE EXCEPTION 'An already finished reservation was processed again';
        END IF;
        IF EXISTS (SELECT FROM private.integration_followup_inbox WHERE finished_at IS NULL)
           OR (SELECT count(*) FROM public.business_events WHERE event_type='FOLLOWUP_DUE')<>2 THEN
            RAISE EXCEPTION 'Recovery recreated a BAND send or retained a finished admission';
        END IF;
    END $$;
    ROLLBACK;
    """)


def test_receipt_exclusivity_cross_scope_and_replay(recovered_db):
    setup, _ = _fixture_parts()
    # Only local offline fixtures are persisted, in this dedicated database.
    _sql(recovered_db, setup + """
    SELECT pg_temp.stage_recovered_payment('synthetic-receipt-first');
    SELECT pg_temp.stage_recovered_payment('synthetic-receipt-second');
    """ + _make_due() + """
    SELECT public.payment_worker_step(snapshot->'scope','scheduler',(snapshot->>'dispatcher')::uuid)
    FROM recovered_fixture_state;
    COMMIT;
    """)
    claims = []
    for _ in range(2):
        claims.append(json.loads(_sql(recovered_db, """
          SET ROLE service_role;
          SELECT to_jsonb(c) FROM public.claim_band_outbox(clock_timestamp()) c;
        """)))
    assert _sql(recovered_db, "SELECT " + ",".join(
        f"public.begin_band_send({_literal(c['event_id'])},{_literal(c['fence'])},clock_timestamp())"
        for c in claims
    )) == "t|t"
    receipt = str(uuid4())
    statements = []
    for row in claims:
        args = [row[k] for k in ("event_id", "event_key", "room_id", "content", "fence")]
        values = ",".join(map(_literal, [*args, "sent", receipt]))
        statements.append(f"SET ROLE service_role; SELECT public.finish_band_dispatch({values},clock_timestamp());")
    finishes = _concurrently(recovered_db, statements)
    assert sorted(finishes) == ["persisted", "receipt_conflict"]
    winner = claims[finishes.index("persisted")]
    loser = claims[finishes.index("receipt_conflict")]
    owner, wrong = _literal(winner["event_id"]), _literal(loser["event_id"])
    assert _sql(recovered_db, f"""
        SELECT (SELECT count(*) FROM public.business_events WHERE band_receipt_id={_literal(receipt)}),
          (SELECT dispatch_state FROM public.business_events WHERE id={wrong}),
          (SELECT dispatch_started_at IS NOT NULL FROM public.business_events WHERE id={wrong}),
          (SELECT count(*) FROM public.business_events WHERE id={owner} AND dispatch_state='sent');
    """) == "1|uncertain|t|1"

    _sql(recovered_db, f"""
    BEGIN;
    DO $$
    DECLARE
        e public.business_events; incorrect public.business_events; s jsonb; dispatcher uuid;
        c public.commitments; receipt uuid:={_literal(receipt)};
    BEGIN
        SELECT * INTO STRICT e FROM public.business_events WHERE id={owner};
        SELECT * INTO STRICT incorrect FROM public.business_events WHERE id={wrong};
        SELECT * INTO STRICT c FROM public.commitments WHERE followup_event_id=e.id;
        dispatcher:=e.band_sender_id;
        SELECT jsonb_build_object('deployment_id',e.deployment_id,'band_authority',e.band_authority,
            'room_id',e.band_room_id,'atlas_id',a.agent_id,'nexus_id',n.agent_id,'sentinel_id',e.band_recipient_id)
        INTO STRICT s FROM private.band_participants a CROSS JOIN private.band_participants n
        WHERE a.role_name='atlas' AND n.role_name='nexus';
        FOR idx IN 1..4 LOOP
            BEGIN
                PERFORM public.payment_followup_admit(CASE idx
                    WHEN 1 THEN jsonb_set(s,'{{deployment_id}}','"other-deployment"')
                    WHEN 2 THEN jsonb_set(s,'{{band_authority}}','"other-authority"')
                    WHEN 3 THEN jsonb_set(s,'{{room_id}}',to_jsonb(gen_random_uuid()))
                    ELSE s END,receipt,
                    CASE WHEN idx=4 THEN gen_random_uuid() ELSE dispatcher END,
                    e.id,c.id,c.case_id,c.next_check_at);
                RAISE EXCEPTION 'Cross-scope or sender admission accepted';
            EXCEPTION WHEN check_violation THEN NULL;
            END;
        END LOOP;
        PERFORM public.payment_followup_admit(s,receipt,dispatcher,e.id,c.id,c.case_id,c.next_check_at);
        PERFORM public.payment_followup_admit(s,receipt,dispatcher,e.id,c.id,c.case_id,c.next_check_at);
        SELECT * INTO STRICT c FROM public.commitments WHERE followup_event_id=incorrect.id;
        BEGIN
            PERFORM public.payment_followup_admit(s,receipt,dispatcher,incorrect.id,c.id,c.case_id,c.next_check_at);
            RAISE EXCEPTION 'Receipt replay advanced a distinct reservation';
        EXCEPTION WHEN SQLSTATE 'P7501' THEN NULL;
        END;
        IF (SELECT count(*) FROM private.integration_followup_inbox WHERE receipt_id=receipt)<>1
           OR public.begin_band_send(incorrect.id,{_literal(loser['fence'])},clock_timestamp()) THEN
            RAISE EXCEPTION 'Duplicate admission or second POST authorization';
        END IF;
    END $$;
    ROLLBACK;
    """)
    # Keep later tests' fixture setup independent. These are synthetic pending
    # reservations with no inbound processing; the test database is disposable.


def test_recovered_settlement_replay_concurrent_with_two_closure_paths(recovered_db):
    setup, lifecycle = _fixture_parts()
    marker = "    PERFORM public.admit_payment_lifecycle_delivery(scope,verified_receipt,sentinel,atlas,body);"
    before, _ = lifecycle.split(marker)
    _sql(recovered_db, setup + "SELECT pg_temp.stage_recovered_payment('synthetic-lock-review');" +
         _make_due() + before + marker + "END $$; COMMIT;")
    row = json.loads(_sql(recovered_db, """
        SELECT json_build_object('authority',d.authority,'receipt',d.receipt_id,'event',b.id,
            'case_id',d.body->>'case_id','proof',e.id,'fact',to_jsonb(e),'scope',d.scope,
            'dispatcher',(SELECT agent_id FROM private.band_participants WHERE role_name='dispatcher'))
        FROM private.payment_lifecycle_deliveries d
        JOIN public.business_events b ON (b.band_authority,b.band_receipt_id)=(d.authority,d.receipt_id)
        JOIN public.business_evidence e ON e.id=(d.body->'payload'->>'evidence_id')::uuid
        WHERE d.body->>'message_type'='VERIFIED';
    """))
    authority, receipt, event, proof = map(_literal, (row["authority"], row["receipt"], row["event"], row["proof"]))
    fact, scope, dispatcher = map(_literal, (json.dumps(row["fact"]), json.dumps(row["scope"]), row["dispatcher"]))
    action, observed = map(_literal, (row["fact"]["action_id"], row["fact"]["occurred_at"]))
    racing = [
        f"SET ROLE service_role; SELECT public.payment_simulate_settlement({scope}::jsonb,{action},{proof},{observed});",
        f"SELECT private.apply_payment_lifecycle_delivery({authority},{receipt},{event},{proof},'v1');",
        f"SELECT private.recovered_apply_lifecycle({scope}::jsonb,{receipt});",
    ]
    # Make the overlap observable: hold the target payment until all competing
    # transactions are waiting on locks before allowing any to finish.
    payment = _literal(row["fact"]["subject_id"])
    holder_cmd = ["docker", "exec", "-i", "resolveai-pg17-test", "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
                  "-U", "postgres", "-d", recovered_db]
    with subprocess.Popen(holder_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as holder:
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                holder.stdin.write(f"BEGIN; SELECT id FROM public.payments WHERE id={payment} FOR UPDATE;\n")
                holder.stdin.flush()
                assert holder.stdout.readline().strip() == row["fact"]["subject_id"]
                pending = [pool.submit(_sql, recovered_db, f"SET application_name='synthetic-review-{index}'; "
                           "SET lock_timeout='12s'; SET statement_timeout='13s'; " + query)
                           for index, query in enumerate(racing)]
                for _ in range(12):
                    if _sql(recovered_db, """
                        SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                        AND application_name LIKE 'synthetic-review-%' AND wait_event_type='Lock';
                    """) == "3":
                        break
                    time.sleep(0.1)
                else:
                    pytest.fail("All three sessions must overlap while the payment is locked")
                assert _sql(recovered_db, f"SET ROLE service_role; SELECT public.record_business_evidence({fact}::jsonb);") == row["proof"]
                assert _sql(recovered_db, """
                    SET ROLE service_role; DO $$ BEGIN
                    PERFORM public.record_unresolved_followup(gen_random_uuid(),gen_random_uuid());
                    RAISE EXCEPTION 'Legacy case-first scheduler was reachable';
                    EXCEPTION WHEN insufficient_privilege THEN NULL; END $$;
                """) == ""
            finally:
                holder.stdin.write("COMMIT;\n\\quit\n")
                holder.stdin.flush()
                holder.wait(timeout=5)
            replay, business, worker = [future.result() for future in pending]
    assert replay == row["proof"]
    expected = {"state": "closed", "entity_id": row["case_id"]}
    assert json.loads(business) == json.loads(worker) == expected
    assert _sql(recovered_db, f"SET ROLE service_role; SELECT public.payment_worker_step({scope}::jsonb,'atlas',{dispatcher});") == ""
    case = _literal(row["case_id"])
    assert _sql(recovered_db, f"""
        SELECT (SELECT count(*) FROM private.payment_closures WHERE case_id={case}),
               (SELECT count(*) FROM public.agent_logs WHERE case_id={case} AND event_type='verified_payment_closure'),
               (SELECT count(*) FROM private.payment_outcome_jobs WHERE case_id={case});
    """) == "1|1|1"


    # A monitor replay holding payment and case must not try to update an
    # already-bound commitment held by a scheduler transaction.
    monitor = json.loads(_sql(recovered_db, f"""
        SELECT json_build_object('receipt',receipt_id,'commitment',entity_id)
        FROM private.payment_lifecycle_deliveries
        WHERE body->>'message_type'='MONITOR_COMMITMENT' AND body->>'case_id'={case};
    """))
    commitment, monitor_receipt = map(_literal, (monitor["commitment"], monitor["receipt"]))
    with subprocess.Popen(holder_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8") as holder:
        try:
            holder.stdin.write(f"BEGIN; SELECT id FROM public.commitments WHERE id={commitment} FOR UPDATE;\n")
            holder.stdin.flush()
            assert holder.stdout.readline().strip() == monitor["commitment"]
            assert json.loads(_sql(recovered_db, f"""
                SET lock_timeout='2s';
                SELECT private.recovered_apply_lifecycle({scope}::jsonb,{monitor_receipt});
            """)) == {"state": "registered", "entity_id": monitor["commitment"]}
        finally:
            holder.stdin.write("ROLLBACK;\n\\quit\n")
            holder.stdin.flush()
            holder.wait(timeout=5)
