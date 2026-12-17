-- Requires business_evidence.sql and business_enqueue.sql. Business inbox only.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE private.atlas_payment_investigations (
    deployment_id text NOT NULL,
    event_key text NOT NULL,
    scope jsonb NOT NULL,
    customer_id uuid NOT NULL REFERENCES public.customers(id),
    payment_id uuid NOT NULL REFERENCES public.payments(id),
    workflow_id uuid NOT NULL,
    grace_seconds integer NOT NULL CHECK (grace_seconds BETWEEN 1 AND 86400),
    fence uuid,
    lease_until timestamptz,
    case_id uuid REFERENCES public.cases(id),
    outcome text,
    outbox_id uuid UNIQUE REFERENCES public.business_events(id),
    dispatch_id uuid,
    PRIMARY KEY (deployment_id, event_key)
);
ALTER TABLE private.atlas_payment_investigations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON private.atlas_payment_investigations FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.claim_atlas_payment_event(
    p_scope jsonb, p_event_key text, p_customer_id uuid, p_payment_id uuid,
    p_workflow_id uuid, p_grace_seconds integer
)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    investigation private.atlas_payment_investigations;
    deployment text := p_scope->>'deployment_id';
    token uuid := gen_random_uuid();
BEGIN
    IF jsonb_typeof(p_scope) IS DISTINCT FROM 'object'
        OR NOT (p_scope ?& ARRAY['deployment_id','band_authority','room_id','atlas_id','nexus_id','sentinel_id'])
        OR nullif(btrim(deployment), '') IS NULL OR nullif(btrim(p_scope->>'band_authority'), '') IS NULL
        OR num_nonnulls((p_scope->>'room_id')::uuid, (p_scope->>'atlas_id')::uuid,
                        (p_scope->>'nexus_id')::uuid, (p_scope->>'sentinel_id')::uuid) <> 4
        OR p_event_key IS NULL OR length(p_event_key) NOT BETWEEN 1 AND 160 OR btrim(p_event_key) = ''
        OR p_workflow_id IS NULL
        OR NOT EXISTS (SELECT FROM public.payments WHERE id = p_payment_id AND customer_id = p_customer_id) THEN
        RAISE EXCEPTION 'Unbound Atlas source event' USING ERRCODE = '23514';
    END IF;

    INSERT INTO private.atlas_payment_investigations
        (deployment_id, event_key, scope, customer_id, payment_id, workflow_id, grace_seconds)
    VALUES (deployment, p_event_key, p_scope, p_customer_id, p_payment_id, p_workflow_id, p_grace_seconds)
    ON CONFLICT (deployment_id, event_key) DO NOTHING;
    SELECT * INTO STRICT investigation FROM private.atlas_payment_investigations
    WHERE deployment_id = deployment AND event_key = p_event_key FOR UPDATE;
    IF (investigation.scope, investigation.customer_id, investigation.payment_id,
        investigation.workflow_id, investigation.grace_seconds) IS DISTINCT FROM
        (p_scope, p_customer_id, p_payment_id, p_workflow_id, p_grace_seconds) THEN
        RAISE EXCEPTION 'Conflicting Atlas source event' USING ERRCODE = 'P7501';
    END IF;
    IF (investigation.outcome IS NOT NULL AND investigation.outcome <> 'incomplete_evidence')
        OR investigation.lease_until > clock_timestamp() THEN
        RETURN NULL;
    END IF;
    UPDATE private.atlas_payment_investigations SET fence = token, lease_until = clock_timestamp() + interval '60 seconds'
    WHERE deployment_id = deployment AND event_key = p_event_key;
    RETURN token;
END;
$$;

CREATE FUNCTION private.lock_atlas_payment_event(p_deployment text, p_event_key text, p_fence uuid)
RETURNS private.atlas_payment_investigations LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    investigation private.atlas_payment_investigations;
BEGIN
    SELECT * INTO investigation FROM private.atlas_payment_investigations
    WHERE deployment_id = p_deployment AND event_key = p_event_key FOR UPDATE;
    IF NOT FOUND OR p_fence IS NULL OR investigation.fence IS DISTINCT FROM p_fence
        OR investigation.lease_until IS NULL OR investigation.lease_until <= clock_timestamp() THEN
        RAISE EXCEPTION 'Stale Atlas source claim' USING ERRCODE = 'P7502';
    END IF;
    RETURN investigation;
END;
$$;

CREATE FUNCTION private.atlas_payment_is_actionable(p_investigation private.atlas_payment_investigations)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    PERFORM 1 FROM public.payments p JOIN public.business_evidence e ON e.subject_id = p.id
    WHERE p.id = p_investigation.payment_id AND p.customer_id = p_investigation.customer_id
        AND p.status = 'captured' AND p.order_id IS NULL
        AND e.kind = 'PAYMENT_CAPTURED' AND e.synthetic AND e.customer_id = p.customer_id
        AND e.order_id IS NULL AND e.amount = p.amount
        AND e.occurred_at <= clock_timestamp() - make_interval(secs => p_investigation.grace_seconds)
    FOR UPDATE OF p;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION public.get_atlas_payment_case(p_deployment text, p_event_key text, p_fence uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    investigation private.atlas_payment_investigations;
    assigned public.cases;
BEGIN
    investigation := private.lock_atlas_payment_event(p_deployment, p_event_key, p_fence);
    IF NOT private.atlas_payment_is_actionable(investigation) THEN
        RAISE EXCEPTION 'Authoritative capture no longer supports a case' USING ERRCODE = '23514';
    END IF;
    INSERT INTO public.cases (customer_id, payment_id, issue_type, description, status, priority, assigned_agent, band_room_id)
    VALUES (investigation.customer_id, investigation.payment_id, 'payment_mismatch',
        'Captured payment has no associated order after the grace period.', 'detected', 'high', 'atlas',
        investigation.scope->>'room_id')
    ON CONFLICT (payment_id, issue_type)
        WHERE payment_id IS NOT NULL AND status NOT IN ('resolved','failed') DO NOTHING;
    SELECT * INTO STRICT assigned FROM public.cases
    WHERE payment_id = investigation.payment_id AND issue_type = 'payment_mismatch'
        AND status NOT IN ('resolved','failed') FOR UPDATE;
    IF assigned.customer_id IS DISTINCT FROM investigation.customer_id OR assigned.order_id IS NOT NULL
        OR assigned.status NOT IN ('detected', 'investigating') OR assigned.memory_enabled IS NULL
        OR (assigned.band_room_id IS NOT NULL AND assigned.band_room_id <> investigation.scope->>'room_id')
        OR (investigation.case_id IS NOT NULL AND investigation.case_id <> assigned.id) THEN
        RAISE EXCEPTION 'Existing case is incompatible with this source event' USING ERRCODE = '23514';
    END IF;
    PERFORM private.lock_atlas_payment_event(p_deployment, p_event_key, p_fence);
    UPDATE private.atlas_payment_investigations SET case_id = assigned.id
    WHERE deployment_id = p_deployment AND event_key = p_event_key;
    RETURN jsonb_build_object('case_id', assigned.id, 'memory_enabled', assigned.memory_enabled);
END;
$$;

CREATE FUNCTION public.finish_atlas_payment_event(
    p_deployment text, p_event_key text, p_fence uuid, p_outcome text,
    p_outbound_id uuid, p_dispatch_id uuid, p_content text
)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    investigation private.atlas_payment_investigations;
    route jsonb;
    saved_id uuid;
BEGIN
    investigation := private.lock_atlas_payment_event(p_deployment, p_event_key, p_fence);
    IF p_outcome = 'actionable' THEN
        route := p_content::jsonb;
        IF num_nonnulls(p_outbound_id, p_dispatch_id, p_content, investigation.case_id) <> 4
            OR route->>'case_id' IS DISTINCT FROM investigation.case_id::text
            OR route->>'correlation_id' IS DISTINCT FROM investigation.workflow_id::text
            OR route->>'dispatch_id' IS DISTINCT FROM p_dispatch_id::text
            OR route->'payload' IS DISTINCT FROM jsonb_build_object(
                'issue_type', 'payment_mismatch', 'priority', 'high',
                'evidence_summary', 'Captured payment has no associated order after the grace period.',
                'proposed_next_action', 'verify_payment_and_check_reconciliation_eligibility')
            OR NOT private.atlas_payment_is_actionable(investigation) THEN
            RAISE EXCEPTION 'Unbound or stale Atlas decision' USING ERRCODE = '23514';
        END IF;
        UPDATE public.cases SET status = 'investigating', band_room_id = investigation.scope->>'room_id'
        WHERE id = investigation.case_id AND customer_id = investigation.customer_id
            AND payment_id = investigation.payment_id AND issue_type = 'payment_mismatch'
            AND order_id IS NULL AND status IN ('detected','investigating')
            AND (band_room_id IS NULL OR band_room_id = investigation.scope->>'room_id');
        IF NOT FOUND THEN RAISE EXCEPTION 'Atlas case changed' USING ERRCODE = 'P7502'; END IF;
        PERFORM private.lock_atlas_payment_event(p_deployment, p_event_key, p_fence);
        saved_id := private.enqueue_atlas_investigation(p_outbound_id, p_deployment,
            investigation.scope->>'band_authority', (investigation.scope->>'room_id')::uuid,
            (investigation.scope->>'atlas_id')::uuid, (investigation.scope->>'nexus_id')::uuid,
            p_event_key, p_dispatch_id, p_content);
    ELSIF p_outcome IS NULL OR p_outcome NOT IN ('no_issue', 'incomplete_evidence', 'inconsistent_evidence')
        OR num_nonnulls(p_outbound_id, p_dispatch_id, p_content) <> 0
        OR private.atlas_payment_is_actionable(investigation) THEN
        RAISE EXCEPTION 'Invalid or stale Atlas outcome' USING ERRCODE = '23514';
    END IF;
    INSERT INTO public.agent_logs (case_id, agent_name, event_type, decision_summary)
    VALUES (investigation.case_id, 'atlas', 'investigation_decision', p_outcome);
    UPDATE private.atlas_payment_investigations
    SET outcome = p_outcome, fence = NULL, lease_until = NULL, outbox_id = saved_id, dispatch_id = p_dispatch_id
    WHERE deployment_id = p_deployment AND event_key = p_event_key;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION private.lock_atlas_payment_event(text,text,uuid),
    private.atlas_payment_is_actionable(private.atlas_payment_investigations)
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.claim_atlas_payment_event(jsonb,text,uuid,uuid,uuid,integer),
    public.get_atlas_payment_case(text,text,uuid), public.finish_atlas_payment_event(text,text,uuid,text,uuid,uuid,text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_atlas_payment_event(jsonb,text,uuid,uuid,uuid,integer),
    public.get_atlas_payment_case(text,text,uuid), public.finish_atlas_payment_event(text,text,uuid,text,uuid,uuid,text)
    TO service_role;

DO $privileges$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles client JOIN pg_roles reachable
            ON reachable.oid = client.oid OR pg_has_role(client.oid, reachable.oid, 'SET')
        WHERE client.rolname IN ('anon', 'authenticated', 'service_role') AND (
            has_table_privilege(reachable.oid, 'private.atlas_payment_investigations',
                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
            OR has_any_column_privilege(reachable.oid, 'private.atlas_payment_investigations',
                'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_function_privilege(reachable.oid, 'private.lock_atlas_payment_event(text,text,uuid)', 'EXECUTE')
            OR has_function_privilege(reachable.oid,
                'private.atlas_payment_is_actionable(private.atlas_payment_investigations)', 'EXECUTE')
            OR (client.rolname <> 'service_role' AND (
                has_function_privilege(reachable.oid, 'public.claim_atlas_payment_event(jsonb,text,uuid,uuid,uuid,integer)', 'EXECUTE')
                OR has_function_privilege(reachable.oid, 'public.get_atlas_payment_case(text,text,uuid)', 'EXECUTE')
                OR has_function_privilege(reachable.oid, 'public.finish_atlas_payment_event(text,text,uuid,text,uuid,uuid,text)', 'EXECUTE')
            ))
        )
    ) THEN
        RAISE EXCEPTION 'Unexpected Atlas persistence privileges';
    END IF;
END;
$privileges$;
COMMIT;
