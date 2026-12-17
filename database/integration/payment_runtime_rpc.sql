-- Provisional disposable integration RPCs, after payment_workflow.sql.
BEGIN;
DO $$ BEGIN
    IF current_database() !~ '^resolveai_evidence_payment_contract_[a-f0-9]+$' THEN
        RAISE EXCEPTION 'Disposable payment contract database required';
    END IF;
END $$;

CREATE FUNCTION public.payment_outbox_claim(p_deployment text,p_authority text,p_room uuid,p_reconcile boolean)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE event_uuid uuid; leased private.integration_band_routes;
BEGIN
    SELECT e.id INTO event_uuid FROM public.business_events e
    JOIN private.integration_band_routes r ON r.event_id=e.id
    WHERE (r.deployment_id,r.authority,r.room_id)=(p_deployment,p_authority,p_room)
        AND e.status='pending' AND r.receipt_id IS NULL
        AND (r.started_at IS NOT NULL)=p_reconcile
        AND (r.send_expires IS NULL OR r.send_expires<=clock_timestamp())
    ORDER BY e.created_at,e.id LIMIT 1 FOR UPDATE OF e SKIP LOCKED;
    IF NOT FOUND THEN RETURN NULL; END IF;
    UPDATE private.integration_band_routes SET send_fence=gen_random_uuid(),send_expires=clock_timestamp()+interval '60 seconds'
    WHERE event_id=event_uuid RETURNING * INTO STRICT leased;
    RETURN jsonb_build_object('event_id',leased.event_id,'event_key',leased.band_event_key,
        'room_id',leased.room_id,'content',leased.content,'fence',leased.send_fence,
        'expires_at',leased.send_expires,'started_at',leased.started_at);
END $$;

CREATE FUNCTION public.payment_outbox_begin(p_event uuid,p_fence uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    PERFORM FROM public.business_events WHERE id=p_event AND status='pending' FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE private.integration_band_routes SET started_at=clock_timestamp()
    WHERE event_id=p_event AND send_fence=p_fence AND send_expires > clock_timestamp()
        AND started_at IS NULL AND receipt_id IS NULL;
    RETURN FOUND;
END $$;

CREATE FUNCTION public.payment_outbox_finish(p_event uuid,p_fence uuid,p_state text,p_receipt uuid)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE route private.integration_band_routes;
BEGIN
    IF p_state IS NULL OR p_state NOT IN ('sent','uncertain','invalid','unavailable')
        OR (p_state='sent') IS DISTINCT FROM (p_receipt IS NOT NULL) THEN
        RAISE EXCEPTION 'Invalid dispatcher outcome' USING ERRCODE='23514';
    END IF;
    PERFORM FROM public.business_events WHERE id=p_event AND status='pending' FOR UPDATE;
    IF NOT FOUND THEN RETURN 'stale'; END IF;
    SELECT * INTO route FROM private.integration_band_routes
    WHERE event_id=p_event AND send_fence=p_fence AND send_expires>clock_timestamp() FOR UPDATE;
    IF NOT FOUND THEN RETURN 'stale'; END IF;
    IF p_state='sent' THEN
        RETURN private.integration_finish_send(p_event,p_fence,route.content,p_receipt);
    END IF;
    IF (p_state='uncertain') IS DISTINCT FROM (route.started_at IS NOT NULL) THEN
        RETURN 'stale';
    END IF;
    IF p_state='invalid' THEN
        UPDATE public.business_events SET status='invalid' WHERE id=p_event;
    END IF;
    -- Keep the lease expiry as backoff. Attempted rows can only reconcile.
    UPDATE private.integration_band_routes SET send_fence=NULL WHERE event_id=p_event;
    RETURN 'persisted';
END $$;

REVOKE ALL ON FUNCTION public.payment_outbox_claim(text,text,uuid,boolean),
    public.payment_outbox_begin(uuid,uuid),public.payment_outbox_finish(uuid,uuid,text,uuid)
    FROM PUBLIC,anon,authenticated,service_role;
GRANT EXECUTE ON FUNCTION public.payment_outbox_claim(text,text,uuid,boolean),
    public.payment_outbox_begin(uuid,uuid),public.payment_outbox_finish(uuid,uuid,text,uuid) TO service_role;
CREATE TABLE private.integration_followup_inbox (
    authority text NOT NULL, receipt_id uuid NOT NULL, scope jsonb NOT NULL, sender_id uuid NOT NULL,
    reservation_id uuid NOT NULL, commitment_id uuid NOT NULL, case_id uuid NOT NULL,
    scheduled_for timestamptz NOT NULL, finished_at timestamptz,
    PRIMARY KEY (authority,receipt_id),
    CHECK (isfinite(scheduled_for))
);
ALTER TABLE private.integration_followup_inbox ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON private.integration_followup_inbox FROM PUBLIC,anon,authenticated,service_role;

CREATE FUNCTION public.payment_followup_admit(p_scope jsonb,p_receipt uuid,p_sender uuid,
    p_reservation uuid,p_commitment uuid,p_case uuid,p_scheduled timestamptz)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE prior private.integration_followup_inbox;
BEGIN
    INSERT INTO private.integration_followup_inbox(authority,receipt_id,scope,sender_id,reservation_id,
        commitment_id,case_id,scheduled_for)
    VALUES(p_scope->>'band_authority',p_receipt,p_scope,p_sender,p_reservation,p_commitment,p_case,p_scheduled)
    ON CONFLICT (authority,receipt_id) DO NOTHING;
    SELECT * INTO STRICT prior FROM private.integration_followup_inbox
    WHERE authority=p_scope->>'band_authority' AND receipt_id=p_receipt;
    IF (prior.scope,prior.sender_id,prior.reservation_id,prior.commitment_id,prior.case_id,prior.scheduled_for)
        IS DISTINCT FROM (p_scope,p_sender,p_reservation,p_commitment,p_case,p_scheduled) THEN
        RAISE EXCEPTION 'Conflicting follow-up admission' USING ERRCODE='P7501';
    END IF;
    RETURN true;
END $$;

-- Invoked by independently configured worker roles with a server-only token.
-- Each step selects an already admitted and receipt-owned route in its scope.
CREATE FUNCTION public.payment_worker_step(p_scope jsonb,p_role text,p_dispatcher uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE receipt uuid; body jsonb; commitment uuid; fence uuid; applied jsonb; completed uuid;
    authority text:=p_scope->>'band_authority';
BEGIN
    IF p_role='nexus' THEN
        SELECT n.receipt_id,e.payload INTO receipt,body FROM private.nexus_payment_deliveries n
        JOIN private.integration_band_routes r ON r.authority=n.band_authority AND r.receipt_id=n.receipt_id
        JOIN public.business_events e ON e.id=r.event_id
        WHERE n.scope=p_scope AND n.finished_at IS NULL AND e.status='sent' AND r.message_type='INVESTIGATE_CASE'
            AND r.deployment_id=p_scope->>'deployment_id' AND r.room_id=(p_scope->>'room_id')::uuid
            AND r.sender_id=(p_scope->>'atlas_id')::uuid AND r.recipient_id=(p_scope->>'nexus_id')::uuid
        ORDER BY e.created_at,e.id LIMIT 1;
        IF FOUND THEN
            completed:=private.integration_finish_nexus(authority,receipt,body,gen_random_uuid(),
                gen_random_uuid(),gen_random_uuid(),clock_timestamp()+interval '30 seconds');
            IF completed IS NOT NULL THEN RETURN jsonb_build_object('state','refund_accepted'); END IF;
        END IF;
    ELSIF p_role IN ('atlas','sentinel') THEN
        SELECT d.receipt_id INTO receipt FROM private.payment_lifecycle_deliveries d
        JOIN private.integration_band_routes r ON r.authority=d.authority AND r.receipt_id=d.receipt_id
        JOIN public.business_events e ON e.id=r.event_id
        WHERE d.scope=p_scope AND d.state='waiting_receipt' AND e.status='sent'
            AND r.deployment_id=p_scope->>'deployment_id' AND r.room_id=(p_scope->>'room_id')::uuid
            AND r.sender_id=d.sender_id AND r.recipient_id=d.recipient_id AND e.payload=d.body
            AND ((p_role='sentinel' AND d.body->>'message_type'='MONITOR_COMMITMENT')
                 OR (p_role='atlas' AND d.body->>'message_type' IN ('RESOLUTION_RESULT','VERIFIED','ESCALATED')))
        ORDER BY e.created_at,e.id LIMIT 1;
        IF FOUND THEN
            applied:=private.integration_apply_delivery(authority,receipt,'v1');
            IF applied IS NOT NULL THEN RETURN applied; END IF;
        END IF;
        IF p_role='sentinel' THEN
            SELECT i.receipt_id,i.commitment_id INTO receipt,commitment FROM private.integration_followup_inbox i
            JOIN private.payment_commitment_bindings b ON b.commitment_id=i.commitment_id
            JOIN public.commitments c ON c.id=b.commitment_id AND c.case_id=i.case_id
            JOIN private.integration_band_routes r ON r.event_id=i.reservation_id AND r.authority=i.authority
            JOIN public.business_events e ON e.id=r.event_id
            WHERE i.scope=p_scope AND b.scope=p_scope AND i.finished_at IS NULL AND i.sender_id=p_dispatcher
                AND r.sender_id=i.sender_id AND r.receipt_id=i.receipt_id AND e.status='sent'
                AND c.followup_event_id=i.reservation_id AND c.next_check_at=i.scheduled_for
                AND c.status='pending' AND public.read_business_completion(b.action_id)->>'kind'='REFUND_SETTLED'
            ORDER BY c.next_check_at,c.id LIMIT 1;
            IF FOUND THEN
                -- Finish takes binding before commitment. Take the same locks for claim+finish.
                PERFORM FROM private.payment_commitment_bindings WHERE commitment_id=commitment FOR UPDATE;
                fence:=gen_random_uuid();
                IF private.integration_claim_payment_verification(commitment,receipt,fence) THEN
                    PERFORM private.integration_finish_payment_verification(commitment,fence,gen_random_uuid());
                    UPDATE private.integration_followup_inbox SET finished_at=clock_timestamp()
                    WHERE integration_followup_inbox.authority=p_scope->>'band_authority'
                        AND receipt_id=receipt;
                    RETURN jsonb_build_object('state','verified');
                END IF;
            END IF;
        END IF;
    ELSIF p_role='scheduler' THEN
        SELECT c.id INTO commitment FROM public.commitments c
        JOIN private.payment_commitment_bindings b ON b.commitment_id=c.id
        JOIN public.cases k ON k.id=c.case_id
        WHERE b.scope=p_scope AND c.status='pending' AND c.followup_event_id IS NULL
            AND c.next_check_at<=clock_timestamp() AND k.issue_type='payment_mismatch'
            AND k.status='awaiting_verification'
        ORDER BY c.next_check_at,c.id LIMIT 1;
        IF FOUND THEN
            PERFORM private.integration_reserve_payment_followup(commitment,gen_random_uuid(),p_dispatcher);
            RETURN jsonb_build_object('state','followup_reserved');
        END IF;
    ELSE
        RAISE EXCEPTION 'Unsupported payment worker role' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;

CREATE FUNCTION public.payment_simulate_settlement(p_scope jsonb,p_action uuid,p_evidence uuid,p_observed timestamptz)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM private.nexus_payment_deliveries
        WHERE scope=p_scope AND action_id=p_action AND finished_at IS NOT NULL) THEN
        RAISE EXCEPTION 'Unknown synthetic action in this scope' USING ERRCODE='23514';
    END IF;
    RETURN private.integration_record_simulated_settlement(p_action,p_evidence,p_observed);
END $$;

REVOKE ALL ON FUNCTION public.payment_followup_admit(jsonb,uuid,uuid,uuid,uuid,uuid,timestamptz),
    public.payment_worker_step(jsonb,text,uuid),public.payment_simulate_settlement(jsonb,uuid,uuid,timestamptz)
    FROM PUBLIC,anon,authenticated,service_role;
GRANT EXECUTE ON FUNCTION public.payment_followup_admit(jsonb,uuid,uuid,uuid,uuid,uuid,timestamptz),
    public.payment_worker_step(jsonb,text,uuid),public.payment_simulate_settlement(jsonb,uuid,uuid,timestamptz)
    TO service_role;
COMMIT;
