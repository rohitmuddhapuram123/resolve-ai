-- Synthetic test only. All provider UUIDs here are offline fixture receipts.
BEGIN;
CREATE FUNCTION pg_temp.fixture_band_delivery(event_uuid uuid, receipt_uuid uuid)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE fence uuid := gen_random_uuid(); body text;
BEGIN
    SELECT content INTO STRICT body FROM private.integration_band_routes WHERE event_id=event_uuid;
    IF NOT private.integration_claim_send(event_uuid,fence) THEN RAISE EXCEPTION 'Expected initial attempt'; END IF;
    IF private.integration_finish_send(event_uuid,gen_random_uuid(),body,receipt_uuid) <> 'stale' THEN
        RAISE EXCEPTION 'Stale send fence was accepted';
    END IF;
    IF private.integration_finish_send(event_uuid,fence,body,receipt_uuid) <> 'persisted' THEN
        RAISE EXCEPTION 'Offline provider fixture receipt was not saved';
    END IF;
    RETURN body::jsonb;
END $$;

DO $$
DECLARE
    customer uuid:=gen_random_uuid(); payment uuid:=gen_random_uuid(); workflow uuid:=gen_random_uuid();
    room uuid:=gen_random_uuid(); atlas uuid:=gen_random_uuid(); nexus uuid:=gen_random_uuid();
    sentinel uuid:=gen_random_uuid(); dispatcher uuid:=gen_random_uuid();
    scope jsonb:=jsonb_build_object('deployment_id','synthetic-lifecycle','band_authority','offline-fixture',
        'room_id',room,'atlas_id',atlas,'nexus_id',nexus,'sentinel_id',sentinel);
    atlas_event uuid:=gen_random_uuid(); result_event uuid:=gen_random_uuid(); monitor_event uuid:=gen_random_uuid();
    followup_event uuid:=gen_random_uuid(); verified_event uuid:=gen_random_uuid(); action_uuid uuid:=gen_random_uuid();
    atlas_receipt uuid:='00000000-0000-0000-0000-000000000014';
    result_receipt uuid:=gen_random_uuid(); monitor_receipt uuid:=gen_random_uuid();
    followup_receipt uuid:=gen_random_uuid(); verified_receipt uuid:=gen_random_uuid();
    investigation_id uuid:='9da3abf0-36d6-5005-9689-84ccde300235';
    result_id uuid;
    hash bytea;
    target_case uuid; commitment uuid; reference uuid; token uuid; proof uuid:=gen_random_uuid();
    body jsonb; atlas_body jsonb; due timestamptz; outcome jsonb; fact jsonb;
    rpc_runtime boolean := to_regprocedure('public.payment_worker_step(jsonb,text,uuid)') IS NOT NULL;
    attempt_text text; first_started timestamptz; old_fence uuid; replacement_fence uuid;
BEGIN
    IF current_database() !~ '^resolveai_evidence_payment_contract_[a-f0-9]+$' THEN
        RAISE EXCEPTION 'Disposable payment contract database required';
    END IF;
    hash:=public.digest(uuid_send('0bf0f11c-aea7-4ad6-a3d4-96a2feb0b46f'::uuid)
        || convert_to('["RESOLUTION_RESULT","'||atlas_receipt||'"]','UTF8'),'sha1');
    result_id:=encode(substring(set_byte(set_byte(hash,6,(get_byte(hash,6)&15)|80),8,(get_byte(hash,8)&63)|128)
        FOR 16),'hex')::uuid;

    INSERT INTO public.customers(id,name,email) VALUES(customer,'Synthetic lifecycle','synthetic-lifecycle@example.invalid');
    INSERT INTO public.payments(id,customer_id,transaction_ref,amount,status)
        VALUES(payment,customer,'synthetic-offline-capture',24.50,'captured');
    fact:=jsonb_build_object('customer_id',customer,'subject_id',payment,'synthetic',true,'order_id',NULL,
        'amount','24.50','currency','INR','action_id',NULL,'reference',NULL);
    PERFORM public.record_business_evidence(fact||jsonb_build_object('id',gen_random_uuid(),'kind','PAYMENT_CAPTURED',
        'occurred_at',clock_timestamp()-interval '5 minutes'));
    PERFORM public.record_business_evidence(fact||jsonb_build_object('id',gen_random_uuid(),'kind','REFUND_AUTHORIZED',
        'occurred_at',clock_timestamp()-interval '4 minutes'));
    token:=public.claim_atlas_payment_event(scope,'synthetic-payment',customer,payment,workflow,1);
    target_case:=(public.get_atlas_payment_case('synthetic-lifecycle','synthetic-payment',token)->>'case_id')::uuid;
    atlas_body:=jsonb_build_object('message_type','INVESTIGATE_CASE','sender','atlas','recipient','nexus',
        'case_id',target_case,'correlation_id',workflow,'dispatch_id',investigation_id,'payload',jsonb_build_object(
        'issue_type','payment_mismatch','priority','high','evidence_summary','Captured payment has no associated order after the grace period.',
        'proposed_next_action','verify_payment_and_check_reconciliation_eligibility'));
    PERFORM public.finish_atlas_payment_event('synthetic-lifecycle','synthetic-payment',token,'actionable',
        atlas_event,investigation_id,atlas_body::text);
    PERFORM public.admit_nexus_payment_delivery(scope,atlas_receipt,target_case,workflow,investigation_id,result_id);
    due:=clock_timestamp()+interval '2 seconds';
    IF private.integration_finish_nexus('offline-fixture',atlas_receipt,atlas_body,action_uuid,result_event,monitor_event,due) IS NOT NULL THEN
        RAISE EXCEPTION 'Unowned receipt authorized a refund';
    END IF;
    PERFORM pg_temp.fixture_band_delivery(atlas_event,atlas_receipt);
    IF private.integration_finish_nexus('offline-fixture',atlas_receipt,atlas_body,action_uuid,result_event,monitor_event,due)
        IS DISTINCT FROM result_event THEN RAISE EXCEPTION 'Refund did not enqueue its result'; END IF;
    IF private.integration_finish_nexus('offline-fixture',atlas_receipt,atlas_body,gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),due)
        IS DISTINCT FROM result_event THEN RAISE EXCEPTION 'Refund replay changed its result'; END IF;
    IF (SELECT count(*) FROM public.agent_actions WHERE case_id=target_case) <> 1 THEN RAISE EXCEPTION 'Expected one refund'; END IF;
    reference:=(SELECT refund_ref::uuid FROM public.payments WHERE id=payment);

    body:=pg_temp.fixture_band_delivery(result_event,result_receipt);
    PERFORM public.admit_payment_lifecycle_delivery(scope,result_receipt,nexus,atlas,body);
    IF rpc_runtime THEN outcome:=public.payment_worker_step(scope,'atlas',dispatcher);
    ELSE outcome:=private.integration_apply_delivery('offline-fixture',result_receipt,'v1'); END IF;
    IF outcome->>'state' IS DISTINCT FROM 'recorded' THEN RAISE EXCEPTION 'Atlas did not record accepted result'; END IF;

    -- Reusing the Atlas fixture receipt must leave the monitoring event attempted.
    old_fence:=gen_random_uuid();
    replacement_fence:=gen_random_uuid();
    IF NOT private.integration_claim_send(monitor_event,old_fence) THEN
        RAISE EXCEPTION 'Expected initial monitoring attempt';
    END IF;
    SELECT content,started_at INTO STRICT attempt_text,first_started
    FROM private.integration_band_routes WHERE event_id=monitor_event;
    IF private.integration_finish_send(monitor_event,old_fence,attempt_text,atlas_receipt) <> 'receipt_conflict'
        OR (SELECT status FROM public.business_events WHERE id=monitor_event) <> 'pending'
        OR (SELECT receipt_id FROM private.integration_band_routes WHERE event_id=atlas_event) IS DISTINCT FROM atlas_receipt THEN
        RAISE EXCEPTION 'Receipt collision changed event or original ownership';
    END IF;
    -- Expire only the synthetic lease; a new fence authorizes reconciliation, never another POST.
    UPDATE private.integration_band_routes SET send_expires=clock_timestamp()-interval '1 second' WHERE event_id=monitor_event;
    IF private.integration_claim_send(monitor_event,replacement_fence)
        OR (SELECT started_at FROM private.integration_band_routes WHERE event_id=monitor_event) IS DISTINCT FROM first_started
        OR private.integration_finish_send(monitor_event,old_fence,attempt_text,monitor_receipt) <> 'stale'
        OR private.integration_finish_send(monitor_event,replacement_fence,attempt_text,monitor_receipt) <> 'persisted' THEN
        RAISE EXCEPTION 'Monitoring receipt did not reconcile with a fresh fence';
    END IF;
    body:=attempt_text::jsonb;
    PERFORM public.admit_payment_lifecycle_delivery(scope,monitor_receipt,nexus,sentinel,body);
    IF rpc_runtime THEN outcome:=public.payment_worker_step(scope,'sentinel',dispatcher);
    ELSE outcome:=private.integration_apply_delivery('offline-fixture',monitor_receipt,'v1'); END IF;
    commitment:=(outcome->>'entity_id')::uuid;
    IF commitment IS NULL OR outcome->>'state' <> 'registered'
        OR private.integration_apply_delivery('offline-fixture',monitor_receipt,'v1') IS DISTINCT FROM outcome
        OR (SELECT count(*) FROM public.commitments WHERE case_id=target_case) <> 1 THEN
        RAISE EXCEPTION 'Expected one idempotent commitment';
    END IF;
    BEGIN
        PERFORM public.admit_payment_lifecycle_delivery(scope,monitor_receipt,nexus,sentinel,
            jsonb_set(body,'{correlation_id}',to_jsonb(gen_random_uuid())));
        RAISE EXCEPTION 'Conflicting monitor admission accepted';
    EXCEPTION WHEN SQLSTATE 'P7501' THEN NULL;
    END;
    PERFORM pg_sleep(greatest(0,extract(epoch FROM due-clock_timestamp()))+0.01);
    IF rpc_runtime THEN
        outcome:=public.payment_worker_step(scope,'scheduler',dispatcher);
        IF outcome->>'state' IS DISTINCT FROM 'followup_reserved' THEN RAISE EXCEPTION 'Scheduler failed to reserve'; END IF;
        SELECT followup_event_id INTO followup_event FROM public.commitments WHERE id=commitment;
    ELSE PERFORM private.integration_reserve_payment_followup(commitment,followup_event,dispatcher); END IF;
    IF (SELECT refund_ref FROM public.payments WHERE id=payment) IS DISTINCT FROM reference::text THEN
        RAISE EXCEPTION 'Follow-up changed stable refund reference';
    END IF;
    PERFORM pg_temp.fixture_band_delivery(followup_event,followup_receipt);
    IF rpc_runtime THEN
        PERFORM public.payment_followup_admit(scope,followup_receipt,dispatcher,followup_event,commitment,target_case,due);
        IF public.payment_worker_step(scope,'sentinel',dispatcher) IS NOT NULL THEN
            RAISE EXCEPTION 'Pending follow-up completed without settlement';
        END IF;
    END IF;
    token:=gen_random_uuid();
    IF NOT private.integration_claim_payment_verification(commitment,followup_receipt,token) THEN
        RAISE EXCEPTION 'Sentinel failed to claim follow-up';
    END IF;
    BEGIN
        PERFORM private.integration_finish_payment_verification(commitment,gen_random_uuid(),verified_event);
        RAISE EXCEPTION 'Wrong Sentinel fence accepted';
    EXCEPTION WHEN SQLSTATE 'P7502' THEN NULL;
    END;
    BEGIN
        PERFORM private.integration_finish_payment_verification(commitment,token,verified_event);
        RAISE EXCEPTION 'Sentinel completed without settlement';
    EXCEPTION WHEN check_violation THEN NULL;
    END;

    UPDATE public.commitments SET lease_until=clock_timestamp()-interval '1 second' WHERE id=commitment;
    BEGIN
        PERFORM private.integration_finish_payment_verification(commitment,token,verified_event);
        RAISE EXCEPTION 'Expired Sentinel fence accepted';
    EXCEPTION WHEN SQLSTATE 'P7502' THEN NULL;
    END;
    token:=gen_random_uuid();
    IF NOT private.integration_claim_payment_verification(commitment,followup_receipt,token) THEN
        RAISE EXCEPTION 'Sentinel failed to reclaim its expired follow-up';
    END IF;

    -- Explicitly synthetic simulator settlement, validated by the evidence ledger.
    IF rpc_runtime THEN
        PERFORM public.payment_simulate_settlement(scope,action_uuid,proof,clock_timestamp());
        UPDATE public.commitments SET lease_until=clock_timestamp()-interval '1 second' WHERE id=commitment;
        outcome:=public.payment_worker_step(scope,'sentinel',dispatcher);
        IF outcome->>'state' IS DISTINCT FROM 'verified' THEN RAISE EXCEPTION 'Sentinel step did not verify'; END IF;
        SELECT r.event_id INTO STRICT verified_event FROM private.integration_band_routes r
        WHERE r.deployment_id=scope->>'deployment_id' AND r.message_type='VERIFIED';
    ELSE
        PERFORM private.integration_record_simulated_settlement(action_uuid,proof,clock_timestamp());
        PERFORM private.integration_finish_payment_verification(commitment,token,verified_event);
    END IF;
    body:=pg_temp.fixture_band_delivery(verified_event,verified_receipt);
    PERFORM public.admit_payment_lifecycle_delivery(scope,verified_receipt,sentinel,atlas,body);
    BEGIN
        IF rpc_runtime THEN outcome:=public.payment_worker_step(scope,'atlas',dispatcher);
        ELSE outcome:=private.integration_apply_delivery('offline-fixture',verified_receipt,'v1'); END IF;
        IF outcome->>'state' IS DISTINCT FROM 'closed'
            OR (SELECT count(*) FROM private.payment_outcome_jobs WHERE case_id=target_case) <> 1
            OR (SELECT count(*) FROM public.agent_logs WHERE case_id=target_case AND event_type='verified_payment_closure') <> 1 THEN
            RAISE EXCEPTION 'Expected closure, audit, and job before forced rollback';
        END IF;
        RAISE EXCEPTION 'Synthetic forced transaction failure' USING ERRCODE='P7599';
    EXCEPTION WHEN SQLSTATE 'P7599' THEN NULL;
    END;
    IF (SELECT status FROM public.cases WHERE id=target_case) <> 'awaiting_verification'
        OR EXISTS(SELECT FROM private.payment_closures WHERE case_id=target_case)
        OR EXISTS(SELECT FROM private.payment_outcome_jobs WHERE case_id=target_case)
        OR EXISTS(SELECT FROM public.agent_logs WHERE case_id=target_case AND event_type='verified_payment_closure') THEN
        RAISE EXCEPTION 'Closure, audit, or job survived forced rollback';
    END IF;
    outcome:=private.integration_apply_delivery('offline-fixture',verified_receipt,'v1');
    IF outcome->>'state' IS DISTINCT FROM 'closed'
        OR private.integration_apply_delivery('offline-fixture',verified_receipt,'v1') IS DISTINCT FROM outcome
        OR (SELECT count(*) FROM private.payment_outcome_jobs WHERE case_id=target_case) <> 1
        OR (SELECT count(*) FROM public.agent_logs WHERE case_id=target_case AND event_type='verified_payment_closure') <> 1 THEN
        RAISE EXCEPTION 'Verified closure was not idempotent';
    END IF;
    RAISE NOTICE 'Synthetic offline lifecycle: one refund, commitment, verified closure, closure audit and memory job; forced rollback passed';
END $$;
ROLLBACK;
