-- Requires nexus_payment.sql. No scheduler or outbox RPC is defined here.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE private.payment_lifecycle_deliveries (
    authority text NOT NULL,
    receipt_id uuid NOT NULL,
    scope jsonb NOT NULL,
    sender_id uuid NOT NULL,
    recipient_id uuid NOT NULL,
    body jsonb NOT NULL,
    outbox_id uuid UNIQUE REFERENCES public.business_events(id),
    state text NOT NULL DEFAULT 'waiting_receipt',
    entity_id uuid,
    PRIMARY KEY (authority, receipt_id)
);
CREATE TABLE private.payment_commitment_bindings (
    action_id uuid NOT NULL REFERENCES public.agent_actions(id),
    promised_action text NOT NULL,
    commitment_id uuid NOT NULL UNIQUE REFERENCES public.commitments(id),
    scope jsonb NOT NULL,
    workflow_id uuid NOT NULL,
    simulator_reference uuid NOT NULL,
    initial_due_at timestamptz NOT NULL,
    initial_next_check_at timestamptz NOT NULL,
    PRIMARY KEY (action_id, promised_action)
);
CREATE TABLE private.payment_closures (
    case_id uuid PRIMARY KEY REFERENCES public.cases(id),
    closure_key text NOT NULL UNIQUE,
    commitment_id uuid NOT NULL REFERENCES public.commitments(id),
    action_id uuid NOT NULL REFERENCES public.agent_actions(id),
    evidence_id uuid NOT NULL REFERENCES public.business_evidence(id),
    workflow_id uuid NOT NULL,
    completed_at timestamptz NOT NULL,
    resolved_at timestamptz NOT NULL,
    policy_version text NOT NULL CHECK (policy_version ~ '^v[0-9]{1,4}(\.[0-9]{1,4}){0,2}$')
);
CREATE TABLE private.payment_outcome_jobs (
    case_id uuid PRIMARY KEY REFERENCES private.payment_closures(case_id),
    document_id text NOT NULL UNIQUE,
    bank_id text,
    operation_id uuid UNIQUE,
    fence uuid UNIQUE,
    lease_until timestamptz,
    state text NOT NULL DEFAULT 'reserved'
        CHECK (state IN ('reserved','submitting','accepted','completed','failed','timed_out','uncertain','disabled'))
);
ALTER TABLE private.payment_lifecycle_deliveries ENABLE ROW LEVEL SECURITY;
ALTER TABLE private.payment_commitment_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE private.payment_closures ENABLE ROW LEVEL SECURITY;
ALTER TABLE private.payment_outcome_jobs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON private.payment_lifecycle_deliveries, private.payment_commitment_bindings,
    private.payment_closures, private.payment_outcome_jobs FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.admit_payment_lifecycle_delivery(
    p_scope jsonb, p_receipt_id uuid, p_sender_id uuid, p_recipient_id uuid, p_body jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    received private.payment_lifecycle_deliveries;
    authority_key text := p_scope->>'band_authority';
    kind text := p_body->>'message_type';
    sender_role text;
    recipient_role text;
BEGIN
    IF kind = 'MONITOR_COMMITMENT' THEN
        sender_role := 'nexus'; recipient_role := 'sentinel';
    ELSIF kind = 'RESOLUTION_RESULT' THEN
        sender_role := 'nexus'; recipient_role := 'atlas';
    ELSIF kind IN ('VERIFIED', 'ESCALATED') THEN
        sender_role := 'sentinel'; recipient_role := 'atlas';
    ELSE
        RAISE EXCEPTION 'Unsupported payment lifecycle route' USING ERRCODE = '23514';
    END IF;
    IF nullif(btrim(authority_key), '') IS NULL OR p_receipt_id IS NULL
        OR num_nonnulls(p_sender_id, p_recipient_id, (p_scope->>'room_id')::uuid,
                        (p_body->>'case_id')::uuid, (p_body->>'correlation_id')::uuid) <> 5
        OR p_body->>'sender' IS DISTINCT FROM sender_role OR p_body->>'recipient' IS DISTINCT FROM recipient_role
        OR p_sender_id IS DISTINCT FROM (p_scope->>(sender_role || '_id'))::uuid
        OR p_recipient_id IS DISTINCT FROM (p_scope->>(recipient_role || '_id'))::uuid
        OR jsonb_typeof(p_body->'payload') IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Unbound payment lifecycle route' USING ERRCODE = '23514';
    END IF;
    INSERT INTO private.payment_lifecycle_deliveries (authority, receipt_id, scope, sender_id, recipient_id, body)
    VALUES (authority_key, p_receipt_id, p_scope, p_sender_id, p_recipient_id, p_body)
    ON CONFLICT (authority, receipt_id) DO NOTHING;
    SELECT * INTO STRICT received FROM private.payment_lifecycle_deliveries
    WHERE authority = authority_key AND receipt_id = p_receipt_id FOR UPDATE;
    IF (received.scope, received.sender_id, received.recipient_id, received.body)
        IS DISTINCT FROM (p_scope, p_sender_id, p_recipient_id, p_body) THEN
        RAISE EXCEPTION 'Conflicting lifecycle delivery' USING ERRCODE = 'P7501';
    END IF;
    RETURN jsonb_build_object('state', received.state, 'entity_id', received.entity_id);
END;
$$;

-- The future owner-only caller must establish receipt ownership and route
-- scope using Sarvani's provider in this transaction. For VERIFIED it must
-- also identify the evidence ID from the committed Sentinel outcome.
CREATE FUNCTION private.apply_payment_lifecycle_delivery(
    p_authority text, p_receipt_id uuid, p_verified_outbox_id uuid,
    p_committed_evidence_id uuid, p_policy_version text
) RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp SET timezone = 'UTC' AS $$
DECLARE
    received private.payment_lifecycle_deliveries;
    origin private.nexus_payment_deliveries;
    binding private.payment_commitment_bindings;
    ticket public.commitments;
    assigned public.cases;
    action public.agent_actions;
    payment public.payments;
    proof public.business_evidence;
    closure private.payment_closures;
    payload jsonb;
    kind text;
    target_case uuid;
    bound_payment_id uuid;
    workflow uuid;
    action_id_value uuid;
    reference_value uuid;
    target_commitment uuid;
    due timestamptz;
    next_check timestamptz;
    closed_at timestamptz;
    result_state text := 'recorded';
    result_id uuid;
    close_key text;
BEGIN
    SELECT * INTO received FROM private.payment_lifecycle_deliveries
    WHERE authority = p_authority AND receipt_id = p_receipt_id FOR UPDATE;
    IF NOT FOUND OR p_verified_outbox_id IS NULL OR NOT EXISTS (
        SELECT FROM public.business_events b WHERE b.id = p_verified_outbox_id
            AND b.event_type = received.body->>'message_type' AND b.payload = received.body
    ) THEN
        RAISE EXCEPTION 'Lifecycle receipt or stored envelope does not match' USING ERRCODE = '23514';
    END IF;
    IF received.outbox_id IS NOT NULL THEN
        IF received.outbox_id <> p_verified_outbox_id
            OR (received.body->>'message_type' = 'VERIFIED'
                AND p_committed_evidence_id IS DISTINCT FROM (received.body->'payload'->>'evidence_id')::uuid) THEN
            RAISE EXCEPTION 'Conflicting lifecycle receipt owner' USING ERRCODE = 'P7501';
        END IF;
        RETURN jsonb_build_object('state', received.state, 'entity_id', received.entity_id);
    END IF;

    kind := received.body->>'message_type';
    payload := received.body->'payload';
    target_case := (received.body->>'case_id')::uuid;
    workflow := (received.body->>'correlation_id')::uuid;
    action_id_value := (payload->>'action_id')::uuid;
    IF kind = 'RESOLUTION_RESULT' AND payload->>'status' IS DISTINCT FROM 'awaiting_verification' THEN
        PERFORM 1 FROM private.nexus_payment_deliveries n JOIN public.cases c ON c.id = n.case_id
        WHERE n.result_event_id = p_verified_outbox_id AND n.finished_at IS NOT NULL
            AND n.non_acceptance_content::jsonb = received.body
            AND n.result_dispatch_id::text = received.body->>'dispatch_id'
            AND n.case_id = target_case AND n.workflow_id = workflow AND n.scope = received.scope
            AND c.band_room_id = received.scope->>'room_id' AND c.issue_type = 'payment_mismatch'
            AND c.status NOT IN ('resolved','failed') AND c.resolved_at IS NULL
        FOR SHARE OF c;
        IF NOT FOUND THEN RAISE EXCEPTION 'Unbound or stale Nexus non-acceptance' USING ERRCODE = '23514'; END IF;
        INSERT INTO public.agent_logs (case_id, agent_name, event_type, decision_summary, band_message_id)
        VALUES (target_case, 'atlas', 'payment_lifecycle_result', payload->>'reason', p_receipt_id::text);
        UPDATE private.payment_lifecycle_deliveries SET outbox_id = p_verified_outbox_id,
            state = 'recorded', entity_id = target_case
        WHERE authority = p_authority AND receipt_id = p_receipt_id;
        RETURN jsonb_build_object('state', 'recorded', 'entity_id', target_case);
    END IF;
    SELECT * INTO origin FROM private.nexus_payment_deliveries n
    WHERE n.action_id = action_id_value AND n.case_id = target_case
        AND n.workflow_id = workflow AND n.scope = received.scope AND n.finished_at IS NOT NULL;
    IF NOT FOUND THEN RAISE EXCEPTION 'Lifecycle action provenance is missing' USING ERRCODE = '23514'; END IF;

    IF kind IN ('VERIFIED','ESCALATED') THEN
        target_commitment := (payload->>'commitment_id')::uuid;
        SELECT * INTO binding FROM private.payment_commitment_bindings b
        WHERE b.commitment_id = target_commitment AND b.action_id = action_id_value
            AND b.scope = received.scope AND b.workflow_id = workflow FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION 'Unbound lifecycle commitment' USING ERRCODE = '23514'; END IF;
        SELECT * INTO STRICT ticket FROM public.commitments WHERE id = target_commitment FOR UPDATE;
        IF ticket.case_id <> target_case OR ticket.promised_action <> 'verify_refund_settlement' THEN
            RAISE EXCEPTION 'Commitment does not match the payment case' USING ERRCODE = '23514';
        END IF;
    END IF;

    SELECT c.payment_id INTO STRICT bound_payment_id FROM public.cases c WHERE c.id = target_case;
    SELECT * INTO STRICT payment FROM public.payments p WHERE p.id = bound_payment_id FOR SHARE;
    SELECT * INTO STRICT assigned FROM public.cases c
    WHERE c.id = target_case AND c.payment_id = bound_payment_id FOR UPDATE;
    SELECT * INTO STRICT action FROM public.agent_actions a WHERE a.id = action_id_value FOR SHARE;
    reference_value := (action.result_data->>'reference')::uuid;
    IF assigned.issue_type IS DISTINCT FROM 'payment_mismatch' OR assigned.order_id IS NOT NULL
        OR assigned.band_room_id IS DISTINCT FROM received.scope->>'room_id'
        OR payment.customer_id IS DISTINCT FROM assigned.customer_id OR payment.order_id IS NOT NULL
        OR payment.status IS DISTINCT FROM 'captured' OR reference_value IS NULL
        OR payment.refund_ref IS DISTINCT FROM reference_value::text
        OR action.case_id <> assigned.id OR action.status IS DISTINCT FROM 'accepted'
        OR action.agent_name IS DISTINCT FROM 'nexus' OR action.action_type IS DISTINCT FROM 'simulated_refund'
        OR action.idempotency_key IS DISTINCT FROM 'simulated_refund:' || payment.id::text
        OR action.request_data->>'subject_id' IS DISTINCT FROM payment.id::text
        OR (action.request_data->>'amount')::numeric IS DISTINCT FROM payment.amount
        OR action.request_data->>'currency' IS DISTINCT FROM 'INR'
        OR (kind IN ('VERIFIED','ESCALATED') AND binding.simulator_reference IS DISTINCT FROM reference_value) THEN
        RAISE EXCEPTION 'Inconsistent payment lifecycle binding' USING ERRCODE = '23514';
    END IF;

    IF kind = 'MONITOR_COMMITMENT' THEN
        due := (payload->>'due_at')::timestamptz;
        next_check := (payload->>'next_check_at')::timestamptz;
        IF payload->>'promised_action' IS DISTINCT FROM 'verify_refund_settlement'
            OR payload->>'responsible_party' IS DISTINCT FROM 'sentinel'
            OR payload->>'status' IS DISTINCT FROM 'pending'
            OR payload->>'action_type' IS DISTINCT FROM 'simulated_refund'
            OR (payload->>'reference')::uuid IS DISTINCT FROM reference_value
            OR due IS NULL OR NOT isfinite(due) OR next_check IS NULL OR NOT isfinite(next_check)
            OR due IS DISTINCT FROM (action.result_data->>'due_at')::timestamptz
            OR next_check IS DISTINCT FROM (action.result_data->>'next_check_at')::timestamptz
            OR (action.result_data->>'accepted_at')::timestamptz IS NULL
            OR (action.result_data->>'accepted_at')::timestamptz > least(due, next_check) THEN
            RAISE EXCEPTION 'Monitoring commitment does not match accepted action' USING ERRCODE = '23514';
        END IF;
        SELECT * INTO binding FROM private.payment_commitment_bindings b
        WHERE b.action_id = action_id_value AND b.promised_action = 'verify_refund_settlement';
        IF FOUND THEN
            IF (binding.scope, binding.workflow_id, binding.simulator_reference,
                binding.initial_due_at, binding.initial_next_check_at)
                IS DISTINCT FROM (received.scope, workflow, reference_value, due, next_check) THEN
                RAISE EXCEPTION 'Conflicting commitment registration' USING ERRCODE = 'P7501';
            END IF;
            result_id := binding.commitment_id;
        ELSE
            IF assigned.status <> 'awaiting_verification' OR payment.refund_status NOT IN ('pending','settled')
                OR payment.refund_status IS NULL OR assigned.resolved_at IS NOT NULL THEN
                RAISE EXCEPTION 'Case cannot register a payment commitment' USING ERRCODE = '23514';
            END IF;
            INSERT INTO public.commitments (case_id, promised_action, responsible_party, due_at, next_check_at, status, reminder_count)
            VALUES (target_case, 'verify_refund_settlement', 'Sentinel', due, next_check, 'pending', 0)
            RETURNING id INTO result_id;
            INSERT INTO private.payment_commitment_bindings
                (action_id, promised_action, commitment_id, scope, workflow_id, simulator_reference, initial_due_at, initial_next_check_at)
            VALUES (action_id_value, 'verify_refund_settlement', result_id, received.scope, workflow, reference_value, due, next_check);
        END IF;
        result_state := 'registered';
    ELSIF kind = 'RESOLUTION_RESULT' THEN
        IF origin.result_event_id IS DISTINCT FROM p_verified_outbox_id
            OR origin.result_dispatch_id::text IS DISTINCT FROM received.body->>'dispatch_id'
            OR payload->>'status' IS DISTINCT FROM 'awaiting_verification'
            OR payload->>'reason' IS DISTINCT FROM 'simulated_action_accepted'
            OR payload->>'action_type' IS DISTINCT FROM 'simulated_refund'
            OR assigned.status <> 'awaiting_verification' OR assigned.resolved_at IS NOT NULL THEN
            RAISE EXCEPTION 'Unverified or stale Nexus result' USING ERRCODE = '23514';
        END IF;
        result_id := target_case;
    ELSIF kind = 'ESCALATED' THEN
        IF ticket.status IS DISTINCT FROM 'escalated' OR assigned.status IS DISTINCT FROM 'escalated'
            OR assigned.resolved_at IS NOT NULL
            OR public.read_business_completion(action_id_value)->>'kind' = 'REFUND_SETTLED' THEN
            RAISE EXCEPTION 'Escalation has no committed scheduler decision' USING ERRCODE = '23514';
        END IF;
        result_id := target_case;
    ELSIF kind = 'VERIFIED' THEN
        close_key := 'atlas:close_verified:' || target_case::text;
        IF payload->>'closure_key' IS DISTINCT FROM close_key OR payload->>'resolution' IS DISTINCT FROM 'refund_settled'
            OR p_committed_evidence_id IS NULL OR (payload->>'evidence_id')::uuid IS DISTINCT FROM p_committed_evidence_id
            OR ticket.status IS DISTINCT FROM 'completed' OR ticket.completion_evidence IS NULL
            OR ticket.completed_at IS DISTINCT FROM (payload->>'completed_at')::timestamptz
            OR payment.refund_status IS DISTINCT FROM 'settled' THEN
            RAISE EXCEPTION 'Verified closure requires committed settlement' USING ERRCODE = '23514';
        END IF;
        SELECT * INTO proof FROM public.business_evidence e WHERE e.id = p_committed_evidence_id AND e.synthetic
            AND e.kind = 'REFUND_SETTLED' AND e.action_id = action_id_value AND e.reference = reference_value
            AND e.customer_id = payment.customer_id AND e.subject_id = payment.id AND e.order_id IS NULL
            AND e.amount = payment.amount AND e.currency = 'INR' AND e.occurred_at = ticket.completed_at
            AND e.occurred_at >= (action.result_data->>'accepted_at')::timestamptz
            AND e.occurred_at <= clock_timestamp() FOR SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'Authoritative refund proof is inconsistent' USING ERRCODE = '23514'; END IF;
        SELECT * INTO closure FROM private.payment_closures WHERE case_id = target_case;
        IF FOUND THEN
            IF (closure.commitment_id, closure.action_id, closure.evidence_id, closure.workflow_id, closure.completed_at)
                IS DISTINCT FROM (target_commitment, action_id_value, proof.id, workflow, proof.occurred_at)
                OR assigned.status <> 'resolved' OR assigned.resolved_at IS DISTINCT FROM closure.resolved_at THEN
                RAISE EXCEPTION 'Conflicting verified closure' USING ERRCODE = 'P7501';
            END IF;
        ELSE
            IF assigned.status <> 'awaiting_verification' OR assigned.resolved_at IS NOT NULL
                OR assigned.resolution_evidence IS NOT NULL THEN
                RAISE EXCEPTION 'Case is not awaiting closure' USING ERRCODE = '23514';
            END IF;
            closed_at := clock_timestamp();
            INSERT INTO private.payment_closures
                (case_id, closure_key, commitment_id, action_id, evidence_id, workflow_id, completed_at, resolved_at, policy_version)
            VALUES (target_case, close_key, target_commitment, action_id_value, proof.id, workflow, proof.occurred_at,
                closed_at, p_policy_version);
            UPDATE public.cases SET status = 'resolved', resolved_at = closed_at,
                resolution_summary = 'Verified simulated refund settled',
                resolution_evidence = jsonb_build_object('closure_key', close_key, 'evidence_id', proof.id,
                    'action_id', action_id_value, 'commitment_id', target_commitment, 'resolution', 'refund_settled',
                    'completed_at', proof.occurred_at, 'workflow_id', workflow)
            WHERE id = target_case;
            INSERT INTO public.agent_logs (case_id, agent_name, event_type, decision_summary, band_message_id)
            VALUES (target_case, 'atlas', 'verified_payment_closure', 'Verified simulated refund settled', p_receipt_id::text);
            IF assigned.memory_enabled IS TRUE THEN
                INSERT INTO private.payment_outcome_jobs (case_id, document_id)
                VALUES (target_case, 'synthetic-' || target_case::text);
            END IF;
        END IF;
        result_id := target_case;
        result_state := 'closed';
    ELSE
        RAISE EXCEPTION 'Unsupported payment lifecycle route' USING ERRCODE = '23514';
    END IF;

    IF result_state = 'recorded' THEN
        INSERT INTO public.agent_logs (case_id, agent_name, event_type, decision_summary, band_message_id)
        VALUES (target_case, 'atlas', 'payment_lifecycle_result', kind, p_receipt_id::text);
    END IF;
    UPDATE private.payment_lifecycle_deliveries SET outbox_id = p_verified_outbox_id, state = result_state, entity_id = result_id
    WHERE authority = p_authority AND receipt_id = p_receipt_id;
    RETURN jsonb_build_object('state', result_state, 'entity_id', result_id);
END;
$$;

REVOKE ALL ON FUNCTION private.apply_payment_lifecycle_delivery(text,uuid,uuid,uuid,text)
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.admit_payment_lifecycle_delivery(jsonb,uuid,uuid,uuid,jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.admit_payment_lifecycle_delivery(jsonb,uuid,uuid,uuid,jsonb) TO service_role;

DO $privileges$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles client JOIN pg_roles reachable
            ON reachable.oid = client.oid OR pg_has_role(client.oid, reachable.oid, 'SET')
        CROSS JOIN unnest(ARRAY[
            'private.payment_lifecycle_deliveries'::regclass, 'private.payment_commitment_bindings'::regclass,
            'private.payment_closures'::regclass, 'private.payment_outcome_jobs'::regclass
        ]) AS t(oid)
        WHERE client.rolname IN ('anon','authenticated','service_role') AND (
            has_table_privilege(reachable.oid, t.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
            OR has_any_column_privilege(reachable.oid, t.oid, 'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_function_privilege(reachable.oid, 'private.apply_payment_lifecycle_delivery(text,uuid,uuid,uuid,text)', 'EXECUTE')
            OR (client.rolname IN ('anon','authenticated') AND
                has_function_privilege(reachable.oid, 'public.admit_payment_lifecycle_delivery(jsonb,uuid,uuid,uuid,jsonb)', 'EXECUTE'))
        )
    ) THEN
        RAISE EXCEPTION 'Unexpected payment lifecycle privileges';
    END IF;
END;
$privileges$;
COMMIT;
