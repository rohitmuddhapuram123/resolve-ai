-- Provisional recovered runtime. Load only with the reviewed recovered schema.
BEGIN;
SET LOCAL lock_timeout='5s';
DO $$ BEGIN
    IF current_database() !~ '^resolveai_handoff_[a-f0-9]+$' THEN
        RAISE EXCEPTION 'Disposable recovered database required';
    END IF;
END $$;

CREATE FUNCTION private.recovered_require_scope(s jsonb, dispatcher uuid)
RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF s->>'deployment_id' IS DISTINCT FROM 'resolveai-demo-v1'
      OR s->>'band_authority' IS DISTINCT FROM 'https://api.band.ai'
      OR (SELECT count(*) FROM private.band_participants b
          WHERE b.room_id=(s->>'room_id')::uuid AND b.agent_id=CASE b.role_name
              WHEN 'dispatcher' THEN dispatcher ELSE (s->>(b.role_name||'_id'))::uuid END) <> 4 THEN
        RAISE EXCEPTION 'Recovered runtime scope does not match registered participants' USING ERRCODE='23514';
    END IF;
END $$;

-- Called after locking the admission. Lock and recheck the authoritative
-- sent row inside the same transaction as its consumer.
CREATE FUNCTION private.recovered_owned_event(s jsonb, receipt uuid, sender uuid, recipient uuid, kind text, body jsonb)
RETURNS uuid LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE sent public.business_events; owned uuid;
BEGIN
    SELECT * INTO sent FROM public.business_events e
    WHERE e.band_authority=s->>'band_authority' AND e.band_receipt_id=receipt
      AND e.dispatch_state='sent' AND e.payload=body FOR SHARE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    SELECT l.event_id INTO owned FROM private.lookup_band_receipt(
        s->>'deployment_id',s->>'band_authority',(s->>'room_id')::uuid,sender,recipient,receipt,kind,
        (body->>'dispatch_id')::uuid,sent.band_content) l WHERE l.association='owned';
    RETURN owned;
END $$;

CREATE FUNCTION private.recovered_apply_lifecycle(s jsonb, receipt uuid)
RETURNS jsonb LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE d private.payment_lifecycle_deliveries; owned uuid; proof uuid; kind text; outcome jsonb;
    target_case uuid; target_payment uuid; target_commitment uuid;
BEGIN
    SELECT * INTO STRICT d FROM private.payment_lifecycle_deliveries
    WHERE authority=s->>'band_authority' AND receipt_id=receipt AND scope=s FOR UPDATE;
    kind:=d.body->>'message_type';
    target_case:=(d.body->>'case_id')::uuid;
    IF kind IN ('VERIFIED','ESCALATED') THEN
        target_commitment:=(d.body->'payload'->>'commitment_id')::uuid;
        PERFORM FROM private.payment_commitment_bindings WHERE commitment_id=target_commitment FOR UPDATE;
        PERFORM FROM public.commitments WHERE id=target_commitment FOR UPDATE;
    END IF;
    SELECT c.payment_id INTO STRICT target_payment FROM public.cases c WHERE c.id=target_case;
    PERFORM FROM public.payments WHERE id=target_payment FOR SHARE;
    PERFORM FROM public.cases c WHERE c.id=target_case AND c.payment_id=target_payment FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Payment binding changed' USING ERRCODE='23514'; END IF;
    owned:=private.recovered_owned_event(s,receipt,d.sender_id,d.recipient_id,kind,d.body);
    IF owned IS NULL THEN RETURN NULL; END IF;
    IF kind='VERIFIED' THEN
        SELECT (completion_evidence->>'evidence_id')::uuid INTO proof FROM public.commitments
        WHERE id=target_commitment AND status='completed';
    END IF;
    outcome:=private.apply_payment_lifecycle_delivery(s->>'band_authority',receipt,owned,proof,'v1');
    IF kind='MONITOR_COMMITMENT' AND outcome->>'state'='registered' THEN
        -- The scheduler can lock an already-bound commitment before payment.
        -- An exact registration replay must never request that row lock while
        -- holding the payment and case locks.
        UPDATE public.commitments SET action_id=(d.body->'payload'->>'action_id')::uuid
        WHERE id=(outcome->>'entity_id')::uuid AND action_id IS NULL;
        IF NOT FOUND AND NOT EXISTS (SELECT FROM public.commitments
            WHERE id=(outcome->>'entity_id')::uuid AND action_id=(d.body->'payload'->>'action_id')::uuid) THEN
            RAISE EXCEPTION 'Commitment action binding changed' USING ERRCODE='P7501';
        END IF;
    END IF;
    RETURN outcome;
END $$;

CREATE FUNCTION private.recovered_finish_verified(s jsonb, reservation uuid, commitment_id uuid, fence uuid)
RETURNS uuid LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE job public.commitments; snapshot jsonb; proof jsonb; content jsonb; result uuid:=gen_random_uuid();
BEGIN
    SELECT * INTO STRICT job FROM public.commitments WHERE id=commitment_id FOR UPDATE;
    snapshot:=private.lock_refund_job(job.id,job.case_id);
    IF snapshot IS NULL OR job.followup_event_id IS DISTINCT FROM reservation
      OR job.followup_token IS DISTINCT FROM fence OR fence IS NULL
      OR job.lease_until IS NULL OR job.lease_until<=clock_timestamp()
      OR job.followup_snapshot->'consumed' IS DISTINCT FROM 'true'::jsonb
      OR job.followup_snapshot->'commitment' IS DISTINCT FROM snapshot
      OR NOT EXISTS (SELECT FROM public.business_events e WHERE e.id=reservation
         AND e.dispatch_state='sent' AND e.band_receipt_id::text=job.followup_snapshot->>'receipt'
         AND e.deployment_id=s->>'deployment_id' AND e.band_authority=s->>'band_authority'
         AND e.band_room_id=(s->>'room_id')::uuid AND e.band_recipient_id=(s->>'sentinel_id')::uuid
         AND e.workflow_correlation_id=(snapshot->>'correlation_id')::uuid) THEN
        RAISE EXCEPTION 'Stale recovered verification fence' USING ERRCODE='P7502';
    END IF;
    proof:=public.read_business_completion(job.action_id);
    IF proof->>'kind' IS DISTINCT FROM 'REFUND_SETTLED' OR proof->>'action_id' IS DISTINCT FROM job.action_id::text
      OR proof->>'subject_id' IS DISTINCT FROM snapshot->>'subject_id'
      OR proof->>'customer_id' IS DISTINCT FROM snapshot->>'customer_id'
      OR proof->>'reference' IS DISTINCT FROM snapshot->>'reference' THEN
        RAISE EXCEPTION 'Cannot complete without matching settlement evidence' USING ERRCODE='23514';
    END IF;
    content:=jsonb_build_object('message_type','VERIFIED','case_id',job.case_id,
        'correlation_id',snapshot->>'correlation_id','sender','sentinel','recipient','atlas','payload',
        jsonb_build_object('commitment_id',job.id,'action_id',job.action_id,'evidence_id',proof->>'id',
        'resolution','refund_settled','closure_key','atlas:close_verified:'||job.case_id,'completed_at',proof->>'occurred_at'));
    UPDATE public.commitments SET status='completed',completed_at=(proof->>'occurred_at')::timestamptz,
        completion_evidence=jsonb_build_object('evidence_id',proof->>'id'),lease_until=NULL,followup_token=NULL
    WHERE id=job.id AND lease_until>clock_timestamp();
    IF NOT FOUND THEN RAISE EXCEPTION 'Expired recovered verification fence' USING ERRCODE='P7502'; END IF;
    RETURN private.enqueue_band_event(result,s->>'deployment_id',s->>'band_authority',(s->>'room_id')::uuid,
        (s->>'sentinel_id')::uuid,(s->>'atlas_id')::uuid,'VERIFIED',jsonb_build_object('commitment_id',job.id),
        'verified:'||job.id,NULL,content::text);
END $$;

CREATE FUNCTION public.payment_check_scope(p_scope jsonb,p_dispatcher uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    PERFORM private.recovered_require_scope(p_scope,p_dispatcher);
    RETURN true;
END $$;

ALTER TABLE private.payment_outcome_jobs ADD COLUMN next_poll_at timestamptz;

CREATE FUNCTION public.payment_memory_take(p_scope jsonb,p_dispatcher uuid,p_bank_id text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE chosen uuid;
BEGIN
    PERFORM private.recovered_require_scope(p_scope,p_dispatcher);
    IF p_bank_id IS NULL OR p_bank_id !~ '^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$'
      OR p_bank_id='resolveai-smoke-test' THEN
        RAISE EXCEPTION 'Invalid memory destination' USING ERRCODE='23514';
    END IF;
    SELECT j.case_id INTO chosen FROM private.payment_outcome_jobs j
    JOIN private.payment_closures l ON l.case_id=j.case_id
    JOIN private.payment_commitment_bindings b ON b.commitment_id=l.commitment_id
    JOIN public.cases c ON c.id=j.case_id
    WHERE b.scope=p_scope AND c.status='resolved' AND c.memory_enabled IS TRUE
      AND (j.bank_id IS NULL OR j.bank_id=p_bank_id)
      AND j.state NOT IN ('completed','failed','disabled')
      AND (j.lease_until IS NULL OR j.lease_until<=clock_timestamp())
      AND (j.next_poll_at IS NULL OR j.next_poll_at<=clock_timestamp())
    ORDER BY j.next_poll_at NULLS FIRST,j.case_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED;
    IF chosen IS NOT NULL THEN
        UPDATE private.payment_outcome_jobs SET next_poll_at=clock_timestamp()+interval '30 seconds'
        WHERE case_id=chosen;
    END IF;
    RETURN chosen;
END $$;

CREATE FUNCTION private.recovered_finish_pending(reservation uuid, commitment_id uuid, fence uuid)
RETURNS text LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
DECLARE job public.commitments; snapshot jsonb; proof jsonb; observed text; decision text; reason text;
    notice text; reminder_no integer; content text; checked timestamptz;
BEGIN
    SELECT * INTO STRICT job FROM public.commitments WHERE id=commitment_id FOR UPDATE;
    snapshot:=job.followup_snapshot->'commitment';
    proof:=public.read_business_completion(job.action_id);
    IF proof IS NULL THEN observed:='unavailable';
    ELSIF proof->>'status'='pending' THEN observed:='pending';
    ELSE RAISE EXCEPTION 'Inconsistent unverified evidence' USING ERRCODE='23514';
    END IF;
    checked:=clock_timestamp();
    IF checked<job.due_at THEN
        decision:='waiting';
    ELSIF observed='pending' AND job.reminder_count<3 THEN
        decision:='reminder';
        reminder_no:=job.reminder_count+1;
        notice:='sentinel:reminder:'||job.id||':'||reminder_no;
    ELSE
        decision:='escalated';
        reason:=CASE WHEN observed='pending' THEN 'reminder_limit_reached' ELSE 'unavailable' END;
        notice:='sentinel:escalate:'||job.id;
        content:=jsonb_build_object('case_id',job.case_id,'correlation_id',snapshot->>'correlation_id',
            'message_type','ESCALATED','sender','sentinel','recipient','atlas',
            'payload',jsonb_build_object('action_id',job.action_id,'commitment_id',job.id,'reason',reason))::text;
    END IF;
    IF NOT public.finish_unverified_followup(reservation,job.id,fence,decision,
        observed,notice,reminder_no,content,checked) THEN
        RAISE EXCEPTION 'Unverified follow-up fence changed' USING ERRCODE='P7502';
    END IF;
    RETURN decision;
END $$;

CREATE FUNCTION public.payment_worker_step(p_scope jsonb,p_role text,p_dispatcher uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE n private.nexus_payment_deliveries; i private.integration_followup_inbox;
    event public.business_events; investigation private.atlas_payment_investigations;
    receipt uuid; owned uuid; action_uuid uuid; claim record; applied jsonb; decision text;
BEGIN
    PERFORM private.recovered_require_scope(p_scope,p_dispatcher);
    IF p_role='nexus' THEN
        SELECT n0.* INTO n FROM private.nexus_payment_deliveries n0 JOIN public.business_events e
            ON (e.band_authority,e.band_receipt_id)=(n0.band_authority,n0.receipt_id)
        WHERE n0.scope=p_scope AND n0.finished_at IS NULL AND e.dispatch_state='sent'
        ORDER BY e.created_at,e.id LIMIT 1 FOR UPDATE OF n0 SKIP LOCKED;
        IF NOT FOUND THEN RETURN NULL; END IF;
        SELECT * INTO STRICT event FROM public.business_events
            WHERE band_authority=n.band_authority AND band_receipt_id=n.receipt_id;
        SELECT * INTO STRICT investigation FROM private.atlas_payment_investigations
            WHERE outbox_id=event.id AND scope=n.scope AND case_id=n.case_id AND workflow_id=n.workflow_id
                AND dispatch_id=n.atlas_dispatch_id FOR SHARE;
        PERFORM FROM public.payments WHERE id=investigation.payment_id FOR UPDATE;
        PERFORM FROM public.cases WHERE id=investigation.case_id FOR UPDATE;
        owned:=private.recovered_owned_event(p_scope,n.receipt_id,(p_scope->>'atlas_id')::uuid,
            (p_scope->>'nexus_id')::uuid,'INVESTIGATE_CASE',event.payload);
        IF owned IS DISTINCT FROM investigation.outbox_id THEN RETURN NULL; END IF;
        action_uuid:=gen_random_uuid();
        PERFORM private.finish_nexus_payment_refund(n.band_authority,n.receipt_id,owned,action_uuid,
            gen_random_uuid(),gen_random_uuid(),'band:MONITOR_COMMITMENT:'||action_uuid||':verify_refund_settlement',
            clock_timestamp()+interval '30 seconds');
        UPDATE public.cases SET workflow_correlation_id=n.workflow_id
            WHERE id=n.case_id AND (workflow_correlation_id IS NULL OR workflow_correlation_id=n.workflow_id);
        IF NOT FOUND THEN RAISE EXCEPTION 'Case workflow identity changed' USING ERRCODE='P7501'; END IF;
        RETURN jsonb_build_object('state','refund_accepted');

    ELSIF p_role IN ('atlas','sentinel') THEN
        SELECT d.receipt_id INTO receipt FROM private.payment_lifecycle_deliveries d
        JOIN public.business_events e ON (e.band_authority,e.band_receipt_id)=(d.authority,d.receipt_id)
        WHERE d.scope=p_scope AND d.state='waiting_receipt' AND e.dispatch_state='sent'
          AND e.band_room_id=(p_scope->>'room_id')::uuid AND e.band_sender_id=d.sender_id
          AND e.band_recipient_id=d.recipient_id AND e.payload=d.body
          AND ((p_role='sentinel' AND e.event_type='MONITOR_COMMITMENT')
            OR (p_role='atlas' AND e.event_type IN ('VERIFIED','RESOLUTION_RESULT','ESCALATED')))
        ORDER BY e.created_at,e.id LIMIT 1 FOR UPDATE OF d SKIP LOCKED;
        IF FOUND THEN
            applied:=private.recovered_apply_lifecycle(p_scope,receipt);
            IF applied IS NOT NULL THEN RETURN applied; END IF;
        END IF;
        IF p_role='sentinel' THEN
            SELECT inbox.* INTO i FROM private.integration_followup_inbox inbox
            JOIN public.commitments c ON c.id=inbox.commitment_id AND c.case_id=inbox.case_id
            WHERE inbox.scope=p_scope AND inbox.sender_id=p_dispatcher AND inbox.finished_at IS NULL
              AND c.followup_event_id=inbox.reservation_id AND c.status='pending'
              AND c.next_check_at=inbox.scheduled_for
              AND ((c.followup_token IS NULL AND c.lease_until IS NULL)
                OR (c.followup_token IS NOT NULL AND c.lease_until<=statement_timestamp()))
              AND EXISTS (SELECT FROM public.business_events e WHERE e.id=inbox.reservation_id
                AND e.band_receipt_id=inbox.receipt_id AND e.band_authority=inbox.authority
                AND e.deployment_id=p_scope->>'deployment_id' AND e.band_room_id=(p_scope->>'room_id')::uuid
                AND e.band_sender_id=inbox.sender_id AND e.band_recipient_id=(p_scope->>'sentinel_id')::uuid
                AND e.event_type='FOLLOWUP_DUE' AND e.dispatch_state='sent')
            ORDER BY c.next_check_at,c.id LIMIT 1 FOR UPDATE OF inbox SKIP LOCKED;
            IF NOT FOUND THEN RETURN NULL; END IF;
            SELECT * INTO claim FROM public.begin_followup(i.commitment_id,i.case_id,i.reservation_id,
                i.scheduled_for,(p_scope->>'room_id')::uuid,i.receipt_id);
            IF NOT FOUND AND EXISTS (SELECT FROM public.commitments WHERE id=i.commitment_id
                AND followup_token IS NOT NULL AND lease_until<=clock_timestamp()) THEN
                SELECT * INTO claim FROM private.take_refund_verification(true,i.commitment_id,i.case_id,
                    i.reservation_id,i.scheduled_for,(p_scope->>'room_id')::uuid,i.receipt_id);
            END IF;
            IF claim.fence IS NULL THEN RETURN NULL; END IF;
            IF public.read_business_completion((claim.commitment->>'action_id')::uuid)->>'kind'='REFUND_SETTLED' THEN
                PERFORM private.recovered_finish_verified(p_scope,claim.reservation_id,i.commitment_id,claim.fence);
                decision:='verified';
            ELSE
                decision:=private.recovered_finish_pending(claim.reservation_id,i.commitment_id,claim.fence);
            END IF;
            UPDATE private.integration_followup_inbox SET finished_at=clock_timestamp()
            WHERE authority=i.authority AND receipt_id=i.receipt_id;
            RETURN jsonb_build_object('state',decision);
        END IF;
    ELSIF p_role='scheduler' THEN
        IF private.reserve_bound_followup() IS NOT NULL THEN RETURN jsonb_build_object('state','followup_reserved'); END IF;
    ELSE
        RAISE EXCEPTION 'Unsupported payment worker role' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION private.recovered_require_scope(jsonb,uuid),
    private.recovered_owned_event(jsonb,uuid,uuid,uuid,text,jsonb),
    private.recovered_apply_lifecycle(jsonb,uuid),private.recovered_finish_verified(jsonb,uuid,uuid,uuid),
    private.recovered_finish_pending(uuid,uuid,uuid),
    public.payment_check_scope(jsonb,uuid),public.payment_memory_take(jsonb,uuid,text),
    public.payment_worker_step(jsonb,text,uuid) FROM PUBLIC,anon,authenticated,service_role;
GRANT EXECUTE ON FUNCTION public.payment_check_scope(jsonb,uuid),public.payment_memory_take(jsonb,uuid,text),
    public.payment_worker_step(jsonb,text,uuid) TO service_role;
COMMIT;
