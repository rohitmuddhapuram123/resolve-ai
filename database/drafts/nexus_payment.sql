-- Business inbound state and private refund finish. Requires atlas_payment.sql.
-- Only the future transaction that verifies authoritative receipt ownership may call the private finish.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE private.nexus_payment_deliveries (
    band_authority text NOT NULL,
    receipt_id uuid NOT NULL,
    scope jsonb NOT NULL,
    case_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    atlas_dispatch_id uuid NOT NULL,
    result_dispatch_id uuid NOT NULL,
    atlas_outbox_id uuid REFERENCES public.business_events(id),
    action_id uuid REFERENCES public.agent_actions(id),
    result_event_id uuid REFERENCES public.business_events(id),
    finished_at timestamptz,
    PRIMARY KEY (band_authority, receipt_id)
);
ALTER TABLE private.nexus_payment_deliveries ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON private.nexus_payment_deliveries FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.admit_nexus_payment_delivery(
    p_scope jsonb, p_receipt_id uuid, p_case_id uuid, p_workflow_id uuid,
    p_dispatch_id uuid, p_result_dispatch_id uuid
)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    delivery private.nexus_payment_deliveries;
    authority text := p_scope->>'band_authority';
BEGIN
    IF jsonb_typeof(p_scope) IS DISTINCT FROM 'object' OR nullif(btrim(authority), '') IS NULL
        OR nullif(btrim(p_scope->>'deployment_id'), '') IS NULL
        OR num_nonnulls((p_scope->>'room_id')::uuid, (p_scope->>'atlas_id')::uuid,
                        (p_scope->>'nexus_id')::uuid, (p_scope->>'sentinel_id')::uuid) <> 4
        OR num_nonnulls(p_receipt_id, p_case_id, p_workflow_id, p_dispatch_id, p_result_dispatch_id) <> 5 THEN
        RAISE EXCEPTION 'Incomplete Nexus delivery' USING ERRCODE = '23514';
    END IF;
    INSERT INTO private.nexus_payment_deliveries
        (band_authority, receipt_id, scope, case_id, workflow_id, atlas_dispatch_id, result_dispatch_id)
    VALUES (authority, p_receipt_id, p_scope, p_case_id, p_workflow_id, p_dispatch_id, p_result_dispatch_id)
    ON CONFLICT (band_authority, receipt_id) DO NOTHING;
    SELECT * INTO STRICT delivery FROM private.nexus_payment_deliveries
    WHERE band_authority = authority AND receipt_id = p_receipt_id FOR UPDATE;
    IF (delivery.scope, delivery.case_id, delivery.workflow_id, delivery.atlas_dispatch_id, delivery.result_dispatch_id)
        IS DISTINCT FROM (p_scope, p_case_id, p_workflow_id, p_dispatch_id, p_result_dispatch_id) THEN
        RAISE EXCEPTION 'Conflicting Nexus admission' USING ERRCODE = 'P7501';
    END IF;
    RETURN CASE WHEN delivery.finished_at IS NULL THEN 'waiting_receipt' ELSE 'finished' END;
END;
$$;

-- p_verified_atlas_event is obtained from the real receipt-owner lookup in
-- the calling transaction. This function must remain owner-only.
CREATE FUNCTION private.finish_nexus_payment_refund(
    p_band_authority text, p_receipt_id uuid, p_verified_atlas_event uuid,
    p_action_id uuid, p_result_event_id uuid, p_monitor_event_id uuid,
    p_monitor_event_key text, p_due_at timestamptz
)
RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp SET timezone = 'UTC' AS $$
DECLARE
    delivery private.nexus_payment_deliveries;
    investigation private.atlas_payment_investigations;
    payment public.payments;
    assigned public.cases;
    action_key text;
    refund_reference uuid := gen_random_uuid();
    accepted_at timestamptz;
    due_text text;
    resolution text;
    monitoring text;
    result_id uuid;
BEGIN
    SELECT * INTO delivery FROM private.nexus_payment_deliveries
    WHERE band_authority = p_band_authority AND receipt_id = p_receipt_id FOR UPDATE;
    IF NOT FOUND OR p_verified_atlas_event IS NULL THEN
        RAISE EXCEPTION 'Nexus receipt owner is unavailable' USING ERRCODE = '23514';
    END IF;
    IF delivery.non_acceptance_event_id IS NOT NULL THEN
        RAISE EXCEPTION 'Nexus non-acceptance already reserved' USING ERRCODE = 'P7501';
    END IF;
    IF delivery.finished_at IS NOT NULL THEN
        IF delivery.atlas_outbox_id IS DISTINCT FROM p_verified_atlas_event THEN
            RAISE EXCEPTION 'Conflicting Nexus receipt owner' USING ERRCODE = 'P7501';
        END IF;
        RETURN delivery.result_event_id;
    END IF;

    SELECT * INTO investigation FROM private.atlas_payment_investigations
    WHERE outbox_id = p_verified_atlas_event AND outcome = 'actionable' FOR SHARE;
    IF NOT FOUND OR (investigation.scope, investigation.case_id, investigation.workflow_id, investigation.dispatch_id)
        IS DISTINCT FROM (delivery.scope, delivery.case_id, delivery.workflow_id, delivery.atlas_dispatch_id) THEN
        RAISE EXCEPTION 'Receipt does not own the Nexus handoff' USING ERRCODE = '23514';
    END IF;
    IF num_nonnulls(p_action_id, p_result_event_id, p_monitor_event_id, p_due_at) <> 4
        OR nullif(btrim(p_monitor_event_key), '') IS NULL OR NOT isfinite(p_due_at) THEN
        RAISE EXCEPTION 'Nexus finish requires its canonical monitoring key and deadline' USING ERRCODE = '23514';
    END IF;
    IF NOT private.atlas_payment_is_actionable(investigation) THEN
        RAISE EXCEPTION 'Captured payment is no longer actionable' USING ERRCODE = '23514';
    END IF;
    SELECT * INTO STRICT payment FROM public.payments WHERE id = investigation.payment_id FOR UPDATE;
    SELECT * INTO STRICT assigned FROM public.cases WHERE id = investigation.case_id FOR UPDATE;
    action_key := 'simulated_refund:' || payment.id::text;
    IF EXISTS (SELECT FROM public.agent_actions WHERE idempotency_key = action_key) THEN
        RAISE EXCEPTION 'Refund already reserved' USING ERRCODE = '23505';
    END IF;
    IF assigned.status NOT IN ('detected','investigating') OR assigned.issue_type <> 'payment_mismatch'
        OR assigned.customer_id IS DISTINCT FROM payment.customer_id
        OR assigned.payment_id IS DISTINCT FROM payment.id OR assigned.order_id IS NOT NULL
        OR assigned.band_room_id IS DISTINCT FROM delivery.scope->>'room_id'
        OR assigned.resolved_at IS NOT NULL OR assigned.resolution_evidence IS NOT NULL
        OR payment.refund_status IS DISTINCT FROM 'none' OR payment.refund_ref IS NOT NULL THEN
        RAISE EXCEPTION 'Refund case or payment is no longer eligible' USING ERRCODE = '23514';
    END IF;

    accepted_at := clock_timestamp();
    IF p_due_at <= accepted_at OR NOT EXISTS (
        SELECT FROM public.business_evidence capture JOIN public.business_evidence approval
            ON approval.subject_id = capture.subject_id AND approval.customer_id = capture.customer_id
        WHERE capture.subject_id = payment.id AND capture.customer_id = payment.customer_id
            AND capture.kind = 'PAYMENT_CAPTURED' AND approval.kind = 'REFUND_AUTHORIZED'
            AND capture.synthetic AND approval.synthetic AND capture.order_id IS NULL AND approval.order_id IS NULL
            AND capture.amount = payment.amount AND approval.amount = payment.amount
            AND capture.currency = 'INR' AND approval.currency = 'INR'
            AND approval.occurred_at BETWEEN capture.occurred_at AND accepted_at
    ) THEN
        RAISE EXCEPTION 'Refund lacks current explicit authorization or a future deadline' USING ERRCODE = '23514';
    END IF;

    -- The unique action insert reserves and accepts in a single transaction.
    -- No tool call or independently committed reservation can repeat the refund.
    INSERT INTO public.agent_actions (id, case_id, agent_name, action_type, idempotency_key, request_data, result_data, status)
    VALUES (p_action_id, assigned.id, 'nexus', 'simulated_refund', action_key,
        jsonb_build_object('subject_id', payment.id, 'amount', payment.amount::text, 'currency', 'INR'),
        jsonb_build_object('reference', refund_reference, 'accepted_at', accepted_at,
            'due_at', p_due_at, 'next_check_at', p_due_at), 'accepted');
    UPDATE public.payments SET refund_status = 'pending', refund_ref = refund_reference::text WHERE id = payment.id;
    UPDATE public.cases SET status = 'awaiting_verification' WHERE id = assigned.id;

    due_text := to_char(p_due_at, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"');
    resolution := jsonb_build_object('message_type', 'RESOLUTION_RESULT', 'sender', 'nexus', 'recipient', 'atlas',
        'case_id', assigned.id, 'correlation_id', delivery.workflow_id, 'dispatch_id', delivery.result_dispatch_id,
        'payload', jsonb_build_object('status', 'awaiting_verification', 'reason', 'simulated_action_accepted',
            'action_type', 'simulated_refund', 'action_id', p_action_id))::text;
    monitoring := jsonb_build_object('message_type', 'MONITOR_COMMITMENT', 'sender', 'nexus', 'recipient', 'sentinel',
        'case_id', assigned.id, 'correlation_id', delivery.workflow_id,
        'payload', jsonb_build_object('action_id', p_action_id, 'reference', refund_reference,
            'action_type', 'simulated_refund', 'promised_action', 'verify_refund_settlement',
            'responsible_party', 'sentinel', 'due_at', due_text, 'next_check_at', due_text, 'status', 'pending'))::text;
    result_id := private.enqueue_nexus_resolution(p_result_event_id, delivery.scope->>'deployment_id',
        p_band_authority, (delivery.scope->>'room_id')::uuid, (delivery.scope->>'nexus_id')::uuid,
        (delivery.scope->>'atlas_id')::uuid, p_receipt_id, delivery.result_dispatch_id, resolution,
        p_monitor_event_id, (delivery.scope->>'sentinel_id')::uuid, p_monitor_event_key, monitoring);
    INSERT INTO public.agent_logs (case_id, agent_name, event_type, decision_summary, band_message_id)
    VALUES (assigned.id, 'nexus', 'simulated_action_accepted', 'Simulated refund awaiting verification', p_receipt_id::text);
    UPDATE private.nexus_payment_deliveries SET atlas_outbox_id = p_verified_atlas_event,
        action_id = p_action_id, result_event_id = result_id, finished_at = accepted_at
    WHERE band_authority = p_band_authority AND receipt_id = p_receipt_id;
    RETURN result_id;
END;
$$;

REVOKE ALL ON FUNCTION private.finish_nexus_payment_refund(text,uuid,uuid,uuid,uuid,uuid,text,timestamptz)
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.admit_nexus_payment_delivery(jsonb,uuid,uuid,uuid,uuid,uuid)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.admit_nexus_payment_delivery(jsonb,uuid,uuid,uuid,uuid,uuid)
    TO service_role;

DO $privileges$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles client JOIN pg_roles reachable
            ON reachable.oid = client.oid OR pg_has_role(client.oid, reachable.oid, 'SET')
        WHERE client.rolname IN ('anon', 'authenticated', 'service_role') AND (
            has_table_privilege(reachable.oid, 'private.nexus_payment_deliveries',
                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
            OR has_any_column_privilege(reachable.oid, 'private.nexus_payment_deliveries',
                'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_function_privilege(reachable.oid,
                'private.finish_nexus_payment_refund(text,uuid,uuid,uuid,uuid,uuid,text,timestamptz)', 'EXECUTE')
            OR (client.rolname <> 'service_role' AND has_function_privilege(reachable.oid,
                'public.admit_nexus_payment_delivery(jsonb,uuid,uuid,uuid,uuid,uuid)', 'EXECUTE'))
        )
    ) THEN
        RAISE EXCEPTION 'Unexpected Nexus persistence privileges';
    END IF;
END;
$privileges$;
COMMIT;
