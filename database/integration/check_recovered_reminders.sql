DO $$
DECLARE
    s jsonb:=(SELECT snapshot FROM recovered_fixture_state);
    scope jsonb:=s->'scope';
    commitment uuid:=(s->>'commitment')::uuid;
    target_case uuid:=(s->>'case_uuid')::uuid;
    dispatcher uuid:=(s->>'dispatcher')::uuid;
    reservation uuid; slot timestamptz; receipt uuid; outcome jsonb; result_body jsonb;
BEGIN
    IF public.payment_check_scope(scope,dispatcher) IS NOT TRUE THEN RAISE EXCEPTION 'Approved scope rejected'; END IF;
    BEGIN
        PERFORM public.payment_check_scope(jsonb_set(scope,'{room_id}',to_jsonb(gen_random_uuid())),dispatcher);
        RAISE EXCEPTION 'Unexpected room approved';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    FOR index IN 1..4 LOOP
        outcome:=public.payment_worker_step(scope,'scheduler',dispatcher);
        IF outcome->>'state' IS DISTINCT FROM 'followup_reserved' THEN RAISE EXCEPTION 'Follow-up was not reserved'; END IF;
        SELECT followup_event_id,next_check_at INTO STRICT reservation,slot FROM public.commitments WHERE id=commitment;
        receipt:=gen_random_uuid();
        PERFORM public.payment_followup_admit(scope,receipt,dispatcher,reservation,commitment,target_case,slot);
        IF public.payment_worker_step(scope,'sentinel',dispatcher) IS NOT NULL THEN RAISE EXCEPTION 'Early receipt claimed'; END IF;
        PERFORM pg_temp.send_fixture('FOLLOWUP_DUE',receipt);
        outcome:=public.payment_worker_step(scope,'sentinel',dispatcher);
        IF index<=3 THEN
            IF outcome->>'state' IS DISTINCT FROM 'reminder'
              OR (SELECT reminder_count FROM public.commitments WHERE id=commitment)<>index
              OR (SELECT next_check_at FROM public.commitments WHERE id=commitment)<=clock_timestamp()
              OR (SELECT status FROM public.cases WHERE id=target_case)<>'awaiting_verification' THEN
                RAISE EXCEPTION 'Pending refund reminder did not preserve an unresolved case';
            END IF;
            -- Move the test clock forward without waiting three minutes. Each
            -- new slot is distinct and after the synthetic action acceptance.
            UPDATE public.commitments SET next_check_at=statement_timestamp()-make_interval(secs=>0.001*(4-index))
            WHERE id=commitment;
        ELSE
            IF outcome->>'state' IS DISTINCT FROM 'escalated' THEN RAISE EXCEPTION 'Fourth check did not escalate'; END IF;
            receipt:=gen_random_uuid();
            result_body:=pg_temp.send_fixture('ESCALATED',receipt);
            PERFORM public.admit_payment_lifecycle_delivery(scope,receipt,(s->>'sentinel')::uuid,(s->>'atlas')::uuid,result_body);
            outcome:=public.payment_worker_step(scope,'atlas',dispatcher);
            IF outcome->>'state' IS DISTINCT FROM 'recorded' THEN RAISE EXCEPTION 'Atlas did not record escalation'; END IF;
        END IF;
    END LOOP;
    IF (SELECT reminder_count FROM public.commitments WHERE id=commitment)<>3
       OR (SELECT status FROM public.cases WHERE id=target_case)<>'escalated'
       OR (SELECT count(*) FROM public.notifications WHERE case_id=target_case)<>4
       OR EXISTS (SELECT FROM private.payment_closures WHERE case_id=target_case)
       OR public.payment_memory_take(scope,dispatcher,'synthetic-test-bank') IS NOT NULL THEN
        RAISE EXCEPTION 'Unexpected closed case, memory job or duplicate notification';
    END IF;
    RAISE NOTICE 'Recovered unverified lifecycle passed: three reminders, one escalation, no closure or memory submission';
END $$;
ROLLBACK;
