-- All records and transport receipts in this test are synthetic. No BAND I/O.
BEGIN;
CREATE TEMP TABLE recovered_fixture_state (snapshot jsonb);
CREATE FUNCTION pg_temp.send_fixture(wanted text, receipt uuid)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c record; body jsonb;
BEGIN
    SELECT * INTO STRICT c FROM public.claim_band_outbox(clock_timestamp());
    body:=c.content::jsonb;
    IF body->>'message_type' IS DISTINCT FROM wanted THEN RAISE EXCEPTION 'Unexpected fixture route: %',body->>'message_type'; END IF;
    IF NOT public.begin_band_send(c.event_id,c.fence,clock_timestamp())
       OR public.begin_band_send(c.event_id,c.fence,clock_timestamp()) THEN
        RAISE EXCEPTION 'Expected one POST authorization';
    END IF;
    IF public.finish_band_dispatch(c.event_id,c.event_key,c.room_id,c.content,c.fence,'sent',receipt,clock_timestamp())
       IS DISTINCT FROM 'persisted'::public.band_finish_outcome THEN
        RAISE EXCEPTION 'Fixture receipt did not finish';
    END IF;
    RETURN body;
END $$;
CREATE FUNCTION pg_temp.stage_recovered_payment(source text)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    customer uuid:=gen_random_uuid(); payment uuid:=gen_random_uuid(); workflow uuid:=gen_random_uuid();
    room uuid:=gen_random_uuid(); atlas uuid:=gen_random_uuid(); nexus uuid:=gen_random_uuid();
    sentinel uuid:=gen_random_uuid(); dispatcher uuid:=gen_random_uuid(); scope jsonb;
    atlas_event uuid:=gen_random_uuid(); atlas_receipt uuid:=gen_random_uuid(); monitor_receipt uuid:=gen_random_uuid();
    result_receipt uuid:=gen_random_uuid(); followup_receipt uuid:=gen_random_uuid(); verified_receipt uuid:=gen_random_uuid();
    dispatch uuid;
    case_uuid uuid; commitment uuid; action_uuid uuid; token uuid; reference text; reservation uuid; slot timestamptz;
    outbox jsonb; body jsonb; outcome jsonb; fact jsonb; claim record; kind text;
BEGIN
    IF current_database() !~ '^resolveai_handoff_[a-f0-9]+$' THEN RAISE EXCEPTION 'Disposable database required'; END IF;
    IF has_schema_privilege('service_role','private','USAGE')
      OR has_function_privilege('authenticated','public.claim_band_outbox(timestamptz)','EXECUTE')
      OR NOT has_function_privilege('service_role','public.claim_band_outbox(timestamptz)','EXECUTE') THEN
        RAISE EXCEPTION 'Recovered candidate privileges are not isolated';
    END IF;

    IF EXISTS (SELECT FROM private.band_participants) THEN
        SELECT room_id,agent_id INTO STRICT room,atlas FROM private.band_participants WHERE role_name='atlas';
        SELECT agent_id INTO STRICT nexus FROM private.band_participants WHERE role_name='nexus' AND room_id=room;
        SELECT agent_id INTO STRICT sentinel FROM private.band_participants WHERE role_name='sentinel' AND room_id=room;
        SELECT agent_id INTO STRICT dispatcher FROM private.band_participants WHERE role_name='dispatcher' AND room_id=room;
    ELSE
        INSERT INTO private.band_participants VALUES ('atlas',room,atlas),('nexus',room,nexus),
            ('sentinel',room,sentinel),('dispatcher',room,dispatcher);
    END IF;
    scope:=jsonb_build_object('deployment_id','resolveai-demo-v1','band_authority','https://api.band.ai',
        'room_id',room,'atlas_id',atlas,'nexus_id',nexus,'sentinel_id',sentinel);
    INSERT INTO public.customers(id,name,email) VALUES(customer,'Synthetic recovered runtime',source||'@example.invalid');
    INSERT INTO public.payments(id,customer_id,transaction_ref,amount,status)
        VALUES(payment,customer,source||'-capture',24.50,'captured');
    fact:=jsonb_build_object('customer_id',customer,'subject_id',payment,'synthetic',true,'order_id',NULL,
        'amount','24.50','currency','INR','action_id',NULL,'reference',NULL);
    PERFORM public.record_business_evidence(fact||jsonb_build_object('id',gen_random_uuid(),'kind','PAYMENT_CAPTURED',
        'occurred_at',clock_timestamp()-interval '5 minutes'));
    PERFORM public.record_business_evidence(fact||jsonb_build_object('id',gen_random_uuid(),'kind','REFUND_AUTHORIZED',
        'occurred_at',clock_timestamp()-interval '4 minutes'));
    token:=public.claim_atlas_payment_event(scope,source,customer,payment,workflow,1);
    case_uuid:=(public.get_atlas_payment_case('resolveai-demo-v1',source,token)->>'case_id')::uuid;
    dispatch:=private.band_uuid('INVESTIGATE_CASE',source);
    body:=jsonb_build_object('message_type','INVESTIGATE_CASE','sender','atlas','recipient','nexus',
        'case_id',case_uuid,'correlation_id',workflow,'dispatch_id',dispatch,'payload',jsonb_build_object(
        'issue_type','payment_mismatch','priority','high','evidence_summary','Captured payment has no associated order after the grace period.',
        'proposed_next_action','verify_payment_and_check_reconciliation_eligibility'));
    PERFORM public.finish_atlas_payment_event('resolveai-demo-v1',source,token,'actionable',atlas_event,dispatch,body::text);
    PERFORM public.admit_nexus_payment_delivery(scope,atlas_receipt,case_uuid,workflow,dispatch,
        private.band_uuid('RESOLUTION_RESULT',atlas_receipt::text));
    IF public.payment_worker_step(scope,'nexus',dispatcher) IS NOT NULL THEN RAISE EXCEPTION 'Unowned Atlas receipt advanced Nexus'; END IF;
    PERFORM pg_temp.send_fixture('INVESTIGATE_CASE',atlas_receipt);
    outcome:=public.payment_worker_step(scope,'nexus',dispatcher);
    IF outcome->>'state' IS DISTINCT FROM 'refund_accepted' OR public.payment_worker_step(scope,'nexus',dispatcher) IS NOT NULL THEN
        RAISE EXCEPTION 'Nexus acceptance or replay failed';
    END IF;
    SELECT id INTO STRICT action_uuid FROM public.agent_actions WHERE case_id=case_uuid;
    SELECT refund_ref INTO reference FROM public.payments WHERE id=payment AND refund_status='pending';
    IF reference IS NULL OR (SELECT count(*) FROM public.cases WHERE payment_id=payment)<>1
       OR (SELECT count(*) FROM private.atlas_payment_investigations WHERE payment_id=payment)<>1
       OR NOT EXISTS(SELECT FROM public.business_events WHERE band_event_key='band:MONITOR_COMMITMENT:'||action_uuid||':verify_refund_settlement'
           AND event_key='outbox:'||id AND dispatch_id IS NULL) THEN
        RAISE EXCEPTION 'Missing canonical identity or durable action';
    END IF;

    -- Both result and monitor were queued atomically. Their order is immaterial.
    FOR count IN 1..2 LOOP
        SELECT e.event_type INTO STRICT kind FROM public.business_events e
           WHERE dispatch_state='ready' ORDER BY e.created_at,e.id LIMIT 1;
        IF kind='RESOLUTION_RESULT' THEN
            body:=pg_temp.send_fixture(kind,result_receipt);
            PERFORM public.admit_payment_lifecycle_delivery(scope,result_receipt,nexus,atlas,body);
            outcome:=public.payment_worker_step(scope,'atlas',dispatcher);
            IF outcome->>'state' IS DISTINCT FROM 'recorded' THEN RAISE EXCEPTION 'Atlas result was not recorded'; END IF;
        ELSIF kind='MONITOR_COMMITMENT' THEN
            body:=pg_temp.send_fixture(kind,monitor_receipt);
            PERFORM public.admit_payment_lifecycle_delivery(scope,monitor_receipt,nexus,sentinel,body);
            outcome:=public.payment_worker_step(scope,'sentinel',dispatcher);
            commitment:=(outcome->>'entity_id')::uuid;
            IF outcome->>'state' IS DISTINCT FROM 'registered' THEN RAISE EXCEPTION 'Monitor was not registered'; END IF;
        ELSE RAISE EXCEPTION 'Unexpected paired route'; END IF;
    END LOOP;
    IF (SELECT count(*) FROM public.commitments WHERE case_id=case_uuid AND action_id=action_uuid)<>1 THEN
        RAISE EXCEPTION 'Expected exactly one bound commitment';
    END IF;
    SELECT next_check_at INTO STRICT slot FROM public.commitments WHERE id=commitment;
    INSERT INTO recovered_fixture_state VALUES (jsonb_build_object('scope',scope,'payment',payment,
        'workflow',workflow,'room',room,'atlas',atlas,'sentinel',sentinel,'dispatcher',dispatcher,
        'case_uuid',case_uuid,'commitment',commitment,'action_uuid',action_uuid,'reference',reference,'slot',slot));
END $$;

SELECT pg_temp.stage_recovered_payment('synthetic-payment');

-- A true scheduler poll begins in a new SQL statement. The recovered SQL
-- intentionally tests eligibility with statement_timestamp().
SELECT pg_sleep(greatest(0,extract(epoch FROM (snapshot->>'slot')::timestamptz-clock_timestamp()))+0.02)
FROM recovered_fixture_state;

DO $$
DECLARE
    session_data jsonb:=(SELECT snapshot FROM recovered_fixture_state);
    scope jsonb:=session_data->'scope';
    payment uuid:=(session_data->>'payment')::uuid;
    workflow uuid:=(session_data->>'workflow')::uuid;
    room uuid:=(session_data->>'room')::uuid;
    atlas uuid:=(session_data->>'atlas')::uuid;
    sentinel uuid:=(session_data->>'sentinel')::uuid;
    dispatcher uuid:=(session_data->>'dispatcher')::uuid;
    case_uuid uuid:=(session_data->>'case_uuid')::uuid;
    commitment uuid:=(session_data->>'commitment')::uuid;
    action_uuid uuid:=(session_data->>'action_uuid')::uuid;
    reference text:=session_data->>'reference';
    slot timestamptz:=(session_data->>'slot')::timestamptz;
    followup_receipt uuid:=gen_random_uuid();
    verified_receipt uuid:=gen_random_uuid();
    proof uuid:=gen_random_uuid();
    reservation uuid; outbox jsonb; body jsonb; outcome jsonb; claim record;
    operation uuid:=gen_random_uuid(); memory_claim jsonb;
BEGIN
    outcome:=public.payment_worker_step(scope,'scheduler',dispatcher);
    IF outcome->>'state' IS DISTINCT FROM 'followup_reserved' THEN RAISE EXCEPTION 'Recovered scheduler did not reserve'; END IF;
    SELECT followup_event_id INTO STRICT reservation FROM public.commitments WHERE id=commitment;
    PERFORM public.payment_followup_admit(scope,followup_receipt,dispatcher,reservation,commitment,case_uuid,slot);
    IF EXISTS(SELECT FROM public.begin_followup(commitment,case_uuid,reservation,slot,room,followup_receipt)) THEN
        RAISE EXCEPTION 'Early admission obtained a fence before receipt persistence';
    END IF;
    outbox:=pg_temp.send_fixture('FOLLOWUP_DUE',followup_receipt);
    IF outbox->>'correlation_id' IS DISTINCT FROM reservation::text OR reservation=workflow THEN
        RAISE EXCEPTION 'Reservation and case workflow identities were conflated';
    END IF;
    SELECT * INTO STRICT claim FROM public.begin_followup(commitment,case_uuid,reservation,slot,room,followup_receipt);
    IF claim.commitment->>'correlation_id' IS DISTINCT FROM workflow::text OR claim.reservation_id<>reservation THEN
        RAISE EXCEPTION 'Recovered claim correlation mismatch';
    END IF;
    BEGIN
        PERFORM private.recovered_finish_verified(scope,reservation,commitment,claim.fence);
        RAISE EXCEPTION 'Pending refund was treated as settled';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        PERFORM private.recovered_finish_verified(scope,reservation,commitment,gen_random_uuid());
        RAISE EXCEPTION 'Incorrect fence was accepted';
    EXCEPTION WHEN SQLSTATE 'P7502' THEN NULL;
    END;

    -- Expire only the synthetic lease. The recovered scheduler must reclaim
    -- the original sent reservation, rather than rent a new BAND delivery.
    UPDATE public.commitments SET lease_until=clock_timestamp()-interval '1 second' WHERE id=commitment;
    PERFORM public.payment_simulate_settlement(scope,action_uuid,proof,clock_timestamp());
    outcome:=public.payment_worker_step(scope,'sentinel',dispatcher);
    IF outcome->>'state' IS DISTINCT FROM 'verified'
       OR (SELECT followup_recovery_count FROM public.commitments WHERE id=commitment)<>1
       OR (SELECT refund_ref FROM public.payments WHERE id=payment) IS DISTINCT FROM reference THEN
        RAISE EXCEPTION 'Recovered settlement or expired-fence recovery failed';
    END IF;
    body:=pg_temp.send_fixture('VERIFIED',verified_receipt);
    PERFORM public.admit_payment_lifecycle_delivery(scope,verified_receipt,sentinel,atlas,body);
    BEGIN
        outcome:=public.payment_worker_step(scope,'atlas',dispatcher);
        IF outcome->>'state' IS DISTINCT FROM 'closed' THEN RAISE EXCEPTION 'Atlas failed to close'; END IF;
        RAISE EXCEPTION 'Forced synthetic rollback' USING ERRCODE='P7599';
    EXCEPTION WHEN SQLSTATE 'P7599' THEN NULL;
    END;
    IF EXISTS(SELECT FROM private.payment_closures WHERE case_id=case_uuid)
       OR EXISTS(SELECT FROM private.payment_outcome_jobs WHERE case_id=case_uuid)
       OR EXISTS(SELECT FROM public.agent_logs WHERE case_id=case_uuid AND event_type='verified_payment_closure') THEN
        RAISE EXCEPTION 'Closure effects escaped rollback';
    END IF;
    outcome:=public.payment_worker_step(scope,'atlas',dispatcher);
    IF outcome->>'state' IS DISTINCT FROM 'closed' OR public.payment_worker_step(scope,'atlas',dispatcher) IS NOT NULL
       OR (SELECT count(*) FROM private.payment_closures WHERE case_id=case_uuid)<>1
       OR (SELECT count(*) FROM private.payment_outcome_jobs WHERE case_id=case_uuid)<>1
       OR (SELECT count(*) FROM public.agent_logs WHERE case_id=case_uuid AND event_type='verified_payment_closure')<>1 THEN
        RAISE EXCEPTION 'Expected one closure, audit and memory job';
    END IF;
    IF public.payment_memory_take(scope,dispatcher,'synthetic-test-bank') IS DISTINCT FROM case_uuid
       OR public.payment_memory_take(scope,dispatcher,'synthetic-test-bank') IS NOT NULL THEN
        RAISE EXCEPTION 'Memory job was not leased once';
    END IF;
    memory_claim:=public.claim_payment_outcome_retention(case_uuid,proof,'synthetic-test-bank','synthetic-'||case_uuid,operation);
    IF memory_claim->>'mode' IS DISTINCT FROM 'submit' OR memory_claim->>'operation_id' IS DISTINCT FROM operation::text THEN
        RAISE EXCEPTION 'First memory job was not submitted exactly once';
    END IF;
    UPDATE private.payment_outcome_jobs SET lease_until=clock_timestamp()-interval '1 second',
        next_poll_at=clock_timestamp()-interval '1 second' WHERE case_id=case_uuid;
    IF public.payment_memory_take(scope,dispatcher,'synthetic-test-bank') IS DISTINCT FROM case_uuid THEN
        RAISE EXCEPTION 'Memory job was not recovered after expiry';
    END IF;
    memory_claim:=public.claim_payment_outcome_retention(case_uuid,proof,'synthetic-test-bank','synthetic-'||case_uuid,gen_random_uuid());
    IF memory_claim->>'mode' IS DISTINCT FROM 'poll' OR memory_claim->>'operation_id' IS DISTINCT FROM operation::text THEN
        RAISE EXCEPTION 'Recovered memory job did not preserve the original operation';
    END IF;
    PERFORM public.finish_payment_outcome_retention((memory_claim->>'fence')::uuid,operation,'completed');
    RAISE NOTICE 'Recovered lifecycle passed: one investigation, refund, commitment, settlement, closure, audit and memory job; rollback and stale/expired fences passed.';
END $$;
ROLLBACK;
