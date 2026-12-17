-- Business-owned retention RPCs. Apply after payment_lifecycle.sql.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE FUNCTION public.read_closed_payment_outcome(p_case_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET timezone = 'UTC' AS $$
    SELECT jsonb_build_object('case_id', c.id, 'status', c.status, 'resolved_at', c.resolved_at,
        'memory_enabled', c.memory_enabled IS TRUE AND j.case_id IS NOT NULL, 'policy_version', l.policy_version,
        'synthetic', e.synthetic, 'commitment_id', l.commitment_id, 'action_id', l.action_id,
        'evidence_id', e.id, 'completed_at', l.completed_at, 'resolution', 'refund_settled')
    FROM private.payment_closures l
    JOIN public.cases c ON c.id = l.case_id AND c.resolved_at = l.resolved_at
    JOIN public.business_evidence e ON e.id = l.evidence_id AND e.action_id = l.action_id
    LEFT JOIN private.payment_outcome_jobs j ON j.case_id = l.case_id
    WHERE c.id = p_case_id AND c.status = 'resolved' AND e.synthetic AND e.kind = 'REFUND_SETTLED'
        AND c.resolution_evidence->>'evidence_id' = e.id::text
        AND c.resolution_evidence->>'closure_key' = l.closure_key;
$$;

CREATE FUNCTION public.claim_payment_outcome_retention(
    p_case_id uuid, p_evidence_id uuid, p_bank_id text, p_document_id text, p_proposed_operation_id uuid
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    job private.payment_outcome_jobs;
    new_fence uuid := gen_random_uuid();
    claim_mode text;
BEGIN
    IF p_bank_id IS NULL OR p_bank_id !~ '^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$'
        OR p_bank_id = 'resolveai-smoke-test' OR p_proposed_operation_id IS NULL
        OR p_proposed_operation_id::text !~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
        OR p_document_id IS DISTINCT FROM 'synthetic-' || p_case_id::text THEN
        RAISE EXCEPTION 'Invalid verified outcome retention identity' USING ERRCODE = '23514';
    END IF;
    -- Lock the case policy first, then its durable retention job.
    PERFORM 1 FROM public.cases c JOIN private.payment_closures l ON l.case_id = c.id
    JOIN public.business_evidence e ON e.id = l.evidence_id AND e.action_id = l.action_id
    WHERE c.id = p_case_id AND c.status = 'resolved' AND c.memory_enabled IS TRUE
        AND c.resolved_at = l.resolved_at AND e.id = p_evidence_id AND e.synthetic AND e.kind = 'REFUND_SETTLED'
        AND c.resolution_evidence->>'evidence_id' = e.id::text
        AND c.resolution_evidence->>'closure_key' = l.closure_key
    FOR SHARE OF c;
    IF NOT FOUND THEN RETURN NULL; END IF;

    SELECT * INTO job FROM private.payment_outcome_jobs WHERE case_id = p_case_id FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    IF job.document_id IS DISTINCT FROM p_document_id OR (job.bank_id IS NOT NULL AND job.bank_id <> p_bank_id) THEN
        RAISE EXCEPTION 'Conflicting outcome retention destination' USING ERRCODE = 'P7501';
    END IF;
    IF job.state IN ('completed','failed','disabled') OR job.lease_until > clock_timestamp() THEN RETURN NULL; END IF;
    claim_mode := CASE WHEN job.operation_id IS NULL THEN 'submit' ELSE 'poll' END;
    UPDATE private.payment_outcome_jobs
    SET bank_id = p_bank_id, operation_id = coalesce(job.operation_id, p_proposed_operation_id),
        state = CASE WHEN claim_mode = 'submit' THEN 'submitting' ELSE job.state END,
        fence = new_fence, lease_until = clock_timestamp() + interval '3 minutes'
    WHERE case_id = p_case_id RETURNING * INTO job;
    RETURN jsonb_build_object('mode', claim_mode, 'operation_id', job.operation_id, 'fence', new_fence);
END;
$$;

CREATE FUNCTION public.finish_payment_outcome_retention(p_fence uuid, p_operation_id uuid, p_state text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF p_state IS NULL OR p_state NOT IN ('accepted','completed','failed','timed_out','uncertain','disabled') THEN
        RAISE EXCEPTION 'Invalid memory result state' USING ERRCODE = '23514';
    END IF;
    UPDATE private.payment_outcome_jobs SET state = p_state, fence = NULL, lease_until = NULL
    WHERE operation_id = p_operation_id AND fence = p_fence AND lease_until > clock_timestamp()
        AND state NOT IN ('completed','failed','disabled');
    IF NOT FOUND THEN RAISE EXCEPTION 'Stale memory retention claim' USING ERRCODE = 'P7502'; END IF;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION public.read_closed_payment_outcome(uuid),
    public.claim_payment_outcome_retention(uuid,uuid,text,text,uuid),
    public.finish_payment_outcome_retention(uuid,uuid,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.read_closed_payment_outcome(uuid),
    public.claim_payment_outcome_retention(uuid,uuid,text,text,uuid),
    public.finish_payment_outcome_retention(uuid,uuid,text) TO service_role;

DO $privileges$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles client JOIN pg_roles reachable
            ON reachable.oid = client.oid OR pg_has_role(client.oid, reachable.oid, 'SET')
        WHERE client.rolname IN ('anon','authenticated') AND (
            has_function_privilege(reachable.oid, 'public.read_closed_payment_outcome(uuid)', 'EXECUTE')
            OR has_function_privilege(reachable.oid, 'public.claim_payment_outcome_retention(uuid,uuid,text,text,uuid)', 'EXECUTE')
            OR has_function_privilege(reachable.oid, 'public.finish_payment_outcome_retention(uuid,uuid,text)', 'EXECUTE')
        )
    ) THEN
        RAISE EXCEPTION 'Unexpected payment lifecycle privileges';
    END IF;
END;
$privileges$;
COMMIT;
