-- Provisional offline integration candidate. Apply after all business drafts.
BEGIN;
DO $$ BEGIN
    IF current_database() !~ '^resolveai_evidence_payment_contract_[a-f0-9]+$' THEN
        RAISE EXCEPTION 'Disposable payment contract database required';
    END IF;
END $$;

ALTER TABLE private.integration_band_routes ADD COLUMN send_fence uuid, ADD COLUMN send_expires timestamptz;

-- The one-time POST is permitted only when this returns true. Expired started
-- attempts may be leased again for history reconciliation only.
CREATE FUNCTION private.integration_claim_send(p_event uuid, p_fence uuid)
RETURNS boolean LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE first_attempt boolean;
BEGIN
    IF p_fence IS NULL THEN RAISE EXCEPTION 'Missing send fence' USING ERRCODE='23514'; END IF;
    PERFORM FROM public.business_events WHERE id=p_event AND status='pending' FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Stale send event' USING ERRCODE='P7502'; END IF;
    SELECT started_at IS NULL INTO first_attempt FROM private.integration_band_routes
    WHERE event_id=p_event AND (send_expires IS NULL OR send_expires <= clock_timestamp())
        AND receipt_id IS NULL FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Send already leased' USING ERRCODE='P7502'; END IF;
    UPDATE private.integration_band_routes SET send_fence=p_fence, send_expires=clock_timestamp()+interval '60 seconds',
        started_at=coalesce(started_at,clock_timestamp()) WHERE event_id=p_event;
    RETURN first_attempt;
END $$;

-- Only a trusted transport adapter may supply its receipt and exact attempted content.
CREATE FUNCTION private.integration_finish_send(p_event uuid, p_fence uuid, p_content text, p_receipt uuid)
RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM FROM public.business_events WHERE id=p_event AND status='pending' FOR UPDATE;
    IF NOT FOUND THEN RETURN 'stale'; END IF;
    BEGIN
        UPDATE private.integration_band_routes SET receipt_id=p_receipt,send_fence=NULL,send_expires=NULL
        WHERE event_id=p_event AND send_fence=p_fence AND send_expires > clock_timestamp()
          AND started_at IS NOT NULL AND receipt_id IS NULL AND content=p_content AND p_receipt IS NOT NULL;
        IF NOT FOUND THEN RETURN 'stale'; END IF;
    EXCEPTION WHEN unique_violation THEN
        RETURN 'receipt_conflict';
    END;
    UPDATE public.business_events SET status='sent' WHERE id=p_event;
    RETURN 'persisted';
END $$;

CREATE FUNCTION private.integration_finish_nexus(
    p_authority text,p_receipt uuid,p_body jsonb,p_action uuid,p_result uuid,p_monitor uuid,p_due timestamptz
) RETURNS uuid LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE d private.nexus_payment_deliveries; investigation private.atlas_payment_investigations; owned uuid;
BEGIN
    SELECT * INTO STRICT d FROM private.nexus_payment_deliveries
    WHERE band_authority=p_authority AND receipt_id=p_receipt FOR UPDATE;
    SELECT * INTO investigation FROM private.atlas_payment_investigations i
    WHERE i.deployment_id=d.scope->>'deployment_id' AND i.scope=d.scope AND i.case_id=d.case_id
      AND i.workflow_id=d.workflow_id AND i.dispatch_id=d.atlas_dispatch_id AND i.outcome='actionable'
    FOR SHARE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    PERFORM FROM public.payments WHERE id=investigation.payment_id FOR UPDATE;
    PERFORM FROM public.cases WHERE id=investigation.case_id FOR UPDATE;
    owned := private.integration_sent_band_event(d.scope->>'deployment_id',p_authority,(d.scope->>'room_id')::uuid,
        (d.scope->>'atlas_id')::uuid,(d.scope->>'nexus_id')::uuid,p_receipt,'INVESTIGATE_CASE',p_body);
    IF owned IS NULL OR owned IS DISTINCT FROM investigation.outbox_id THEN RETURN NULL; END IF;
    RETURN private.finish_nexus_payment_refund(p_authority,p_receipt,owned,p_action,p_result,p_monitor,
        private.integration_monitor_key(p_action,'verify_refund_settlement'),p_due);
END $$;

CREATE FUNCTION private.integration_apply_delivery(p_authority text,p_receipt uuid,p_policy text)
RETURNS jsonb LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE d private.payment_lifecycle_deliveries; owned uuid; proof uuid; kind text; bound_payment_id uuid;
BEGIN
    SELECT * INTO STRICT d FROM private.payment_lifecycle_deliveries
    WHERE authority=p_authority AND receipt_id=p_receipt FOR UPDATE;
    kind := d.body->>'message_type';
    -- Match the existing lifecycle binding -> commitment ordering before locking payment.
    IF kind IN ('VERIFIED','ESCALATED') THEN
        PERFORM FROM private.payment_commitment_bindings
        WHERE commitment_id=(d.body->'payload'->>'commitment_id')::uuid FOR UPDATE;
        PERFORM FROM public.commitments WHERE id=(d.body->'payload'->>'commitment_id')::uuid FOR UPDATE;
    END IF;
    SELECT c.payment_id INTO bound_payment_id FROM public.cases c WHERE c.id=(d.body->>'case_id')::uuid;
    PERFORM FROM public.payments WHERE id=bound_payment_id FOR SHARE;
    PERFORM FROM public.cases c WHERE c.id=(d.body->>'case_id')::uuid AND c.payment_id=bound_payment_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Payment case changed' USING ERRCODE='23514'; END IF;
    owned := private.integration_sent_band_event(d.scope->>'deployment_id',p_authority,(d.scope->>'room_id')::uuid,
        d.sender_id,d.recipient_id,p_receipt,kind,d.body);
    IF owned IS NULL THEN RETURN NULL; END IF;
    IF kind='VERIFIED' THEN
        SELECT (completion_evidence->>'evidence_id')::uuid INTO proof FROM public.commitments
        WHERE id=(d.body->'payload'->>'commitment_id')::uuid AND status='completed';
    END IF;
    RETURN private.apply_payment_lifecycle_delivery(p_authority,p_receipt,owned,proof,p_policy);
END $$;

-- This candidate schedules only registered Nexus payment commitments. The
-- existing scheduler's general reminder and escalation paths are untouched.
CREATE FUNCTION private.integration_reserve_payment_followup(p_commitment uuid,p_event uuid,p_dispatcher uuid)
RETURNS uuid LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE b private.payment_commitment_bindings; job public.commitments; c public.cases; p public.payments; body jsonb;
BEGIN
    SELECT * INTO STRICT b FROM private.payment_commitment_bindings WHERE commitment_id=p_commitment FOR UPDATE;
    SELECT * INTO STRICT job FROM public.commitments WHERE id=p_commitment FOR UPDATE;
    SELECT * INTO STRICT c FROM public.cases WHERE id=job.case_id;
    SELECT * INTO STRICT p FROM public.payments WHERE id=c.payment_id FOR SHARE;
    SELECT * INTO STRICT c FROM public.cases WHERE id=job.case_id FOR SHARE;
    IF c.payment_id IS DISTINCT FROM p.id OR c.customer_id IS DISTINCT FROM p.customer_id
       OR c.issue_type <> 'payment_mismatch' OR c.status <> 'awaiting_verification'
       OR job.status <> 'pending' OR job.next_check_at > clock_timestamp()
       OR p.refund_status NOT IN ('pending','settled') OR p.refund_ref IS DISTINCT FROM b.simulator_reference::text
       OR p_dispatcher IS NULL OR p_dispatcher IN ((b.scope->>'atlas_id')::uuid,(b.scope->>'nexus_id')::uuid) THEN
        RAISE EXCEPTION 'Payment follow-up ineligible' USING ERRCODE='23514';
    END IF;
    IF job.followup_event_id IS NOT NULL THEN RETURN job.followup_event_id; END IF;
    body := jsonb_build_object('message_type','FOLLOWUP_DUE','sender','dispatcher','recipient','sentinel',
        'case_id',c.id,'correlation_id',p_event,'payload',jsonb_build_object('commitment_id',p_commitment,
        'scheduled_for',job.next_check_at));
    PERFORM private.enqueue_band_event(p_event,b.scope->>'deployment_id',b.scope->>'band_authority',
        (b.scope->>'room_id')::uuid,p_dispatcher,(b.scope->>'sentinel_id')::uuid,'FOLLOWUP_DUE',
        jsonb_build_object('commitment_id',p_commitment,'scheduled_for',
            to_char(job.next_check_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')),
        'followup:'||p_commitment||':'||extract(epoch FROM job.next_check_at),NULL,body::text);
    UPDATE public.commitments SET followup_event_id=p_event WHERE id=p_commitment;
    RETURN p_event;
END $$;

CREATE FUNCTION private.integration_claim_payment_verification(p_commitment uuid,p_receipt uuid,p_fence uuid)
RETURNS boolean LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    UPDATE public.commitments c SET followup_token=p_fence,lease_until=clock_timestamp()+interval '60 seconds'
    FROM private.payment_commitment_bindings b, private.integration_band_routes r, public.business_events e
    WHERE c.id=p_commitment AND b.commitment_id=c.id AND r.event_id=c.followup_event_id AND e.id=r.event_id
        AND r.receipt_id=p_receipt AND r.authority=b.scope->>'band_authority'
        AND r.deployment_id=b.scope->>'deployment_id' AND r.room_id=(b.scope->>'room_id')::uuid
        AND r.recipient_id=(b.scope->>'sentinel_id')::uuid AND r.message_type='FOLLOWUP_DUE'
        AND r.started_at IS NOT NULL AND e.status='sent' AND e.payload=r.content::jsonb
        AND e.event_type='FOLLOWUP_DUE' AND e.band_event_key=r.band_event_key
        AND e.payload->>'case_id'=c.case_id::text AND e.payload->>'correlation_id'=r.event_id::text
        AND e.payload->'payload'->>'commitment_id'=c.id::text
        AND (e.payload->'payload'->>'scheduled_for')::timestamptz=c.next_check_at
        AND c.status='pending' AND c.next_check_at <= clock_timestamp()
        AND (c.lease_until IS NULL OR c.lease_until <= clock_timestamp()) AND p_fence IS NOT NULL;
    RETURN FOUND;
END $$;

CREATE FUNCTION private.integration_finish_payment_verification(p_commitment uuid,p_fence uuid,p_event uuid)
RETURNS uuid LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE b private.payment_commitment_bindings; job public.commitments; c public.cases; p public.payments;
    proof jsonb; body jsonb; done_at timestamptz;
BEGIN
    SELECT * INTO STRICT b FROM private.payment_commitment_bindings WHERE commitment_id=p_commitment FOR UPDATE;
    SELECT * INTO STRICT job FROM public.commitments WHERE id=p_commitment FOR UPDATE;
    IF job.followup_token IS DISTINCT FROM p_fence OR p_fence IS NULL OR job.lease_until IS NULL
        OR job.lease_until <= clock_timestamp() OR job.status <> 'pending' THEN
        RAISE EXCEPTION 'Stale Sentinel verification fence' USING ERRCODE='P7502';
    END IF;
    SELECT * INTO STRICT c FROM public.cases WHERE id=job.case_id;
    SELECT * INTO STRICT p FROM public.payments WHERE id=c.payment_id FOR SHARE;
    SELECT * INTO STRICT c FROM public.cases WHERE id=job.case_id FOR SHARE;
    proof := public.read_business_completion(b.action_id);
    IF c.payment_id IS DISTINCT FROM p.id OR c.customer_id IS DISTINCT FROM p.customer_id
        OR c.status <> 'awaiting_verification' OR proof->>'kind' IS DISTINCT FROM 'REFUND_SETTLED'
        OR proof->>'subject_id' IS DISTINCT FROM p.id::text
        OR proof->>'reference' IS DISTINCT FROM b.simulator_reference::text THEN
        RAISE EXCEPTION 'No authoritative settlement for this commitment' USING ERRCODE='23514';
    END IF;
    done_at := (proof->>'occurred_at')::timestamptz;
    body := jsonb_build_object('message_type','VERIFIED','sender','sentinel','recipient','atlas',
        'case_id',c.id,'correlation_id',b.workflow_id,'payload',jsonb_build_object(
        'commitment_id',job.id,'action_id',b.action_id,'resolution','refund_settled','evidence_id',proof->>'id',
        'closure_key','atlas:close_verified:'||c.id,'completed_at',done_at));
    UPDATE public.commitments SET status='completed',completed_at=done_at,completion_evidence=jsonb_build_object('evidence_id',proof->>'id'),
        lease_until=NULL,followup_token=NULL WHERE id=job.id AND lease_until > clock_timestamp();
    IF NOT FOUND THEN RAISE EXCEPTION 'Stale Sentinel verification fence' USING ERRCODE='P7502'; END IF;
    RETURN private.enqueue_band_event(p_event,b.scope->>'deployment_id',b.scope->>'band_authority',
        (b.scope->>'room_id')::uuid,(b.scope->>'sentinel_id')::uuid,(b.scope->>'atlas_id')::uuid,'VERIFIED',
        jsonb_build_object('commitment_id',job.id),'verified:'||job.id,NULL,body::text);
END $$;

-- Synthetic commerce state and authoritative evidence commit together. The
-- reference comes from the accepted action and cannot be changed by this call.
CREATE FUNCTION private.integration_record_simulated_settlement(p_action uuid,p_evidence uuid,p_observed timestamptz)
RETURNS uuid LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE c public.cases; p public.payments; a public.agent_actions;
BEGIN
    SELECT c0.* INTO STRICT c FROM public.cases c0 JOIN public.agent_actions a0 ON a0.case_id=c0.id
    WHERE a0.id=p_action;
    SELECT * INTO STRICT p FROM public.payments WHERE id=c.payment_id FOR UPDATE;
    SELECT * INTO STRICT c FROM public.cases WHERE id=c.id FOR SHARE;
    SELECT * INTO STRICT a FROM public.agent_actions WHERE id=p_action FOR SHARE;
    IF c.payment_id IS DISTINCT FROM p.id OR c.customer_id IS DISTINCT FROM p.customer_id
        OR c.issue_type IS DISTINCT FROM 'payment_mismatch' OR c.order_id IS NOT NULL OR p.order_id IS NOT NULL
        OR a.case_id IS DISTINCT FROM c.id OR a.agent_name IS DISTINCT FROM 'nexus'
        OR a.action_type IS DISTINCT FROM 'simulated_refund' OR a.status IS DISTINCT FROM 'accepted'
        OR p.refund_status IS NULL OR p.refund_status NOT IN ('pending','settled')
        OR p.refund_ref IS NULL OR p.refund_ref IS DISTINCT FROM a.result_data->>'reference' THEN
        RAISE EXCEPTION 'Simulator settlement does not bind the accepted action' USING ERRCODE='23514';
    END IF;
    UPDATE public.payments SET refund_status='settled' WHERE id=p.id AND refund_status='pending';
    RETURN public.record_business_evidence(jsonb_build_object('id',p_evidence,'kind','REFUND_SETTLED',
        'customer_id',p.customer_id,'subject_id',p.id,'synthetic',true,'order_id',NULL,
        'amount',p.amount::text,'currency',a.request_data->>'currency','action_id',a.id,
        'reference',p.refund_ref,'occurred_at',p_observed));
END $$;

REVOKE ALL ON FUNCTION private.integration_record_simulated_settlement(uuid,uuid,timestamptz),
    private.integration_claim_send(uuid,uuid),
    private.integration_finish_send(uuid,uuid,text,uuid),
    private.integration_finish_nexus(text,uuid,jsonb,uuid,uuid,uuid,timestamptz),
    private.integration_apply_delivery(text,uuid,text),
    private.integration_reserve_payment_followup(uuid,uuid,uuid),
    private.integration_claim_payment_verification(uuid,uuid,uuid),
    private.integration_finish_payment_verification(uuid,uuid,uuid)
    FROM PUBLIC, anon, authenticated, service_role;
COMMIT;
