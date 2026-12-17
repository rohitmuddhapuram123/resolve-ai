-- One-time migration after 001. Only trusted backend callers may use the RPCs.
BEGIN;
SET LOCAL lock_timeout = '5s';

-- Reservation metadata stays off the wire. The execution fence exists only
-- after authenticated Sentinel receipt. Never serialize these columns to React.
ALTER TABLE public.commitments
    ADD COLUMN followup_event_id uuid REFERENCES public.business_events(id),
    ADD COLUMN followup_snapshot jsonb,
    ADD COLUMN followup_token uuid;

-- Reserve one slot. The scheduler never owns a lease or modifies a prior event.
CREATE FUNCTION public.reserve_followup()
RETURNS uuid
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog SET timezone = 'UTC' AS $$
DECLARE
    job public.commitments%ROWTYPE;
    event_id uuid := gen_random_uuid();
BEGIN
    SELECT c.* INTO job
    FROM public.commitments c JOIN public.cases k ON k.id = c.case_id
    WHERE c.status = 'pending' AND c.responsible_party = 'Sentinel'
      AND c.next_check_at <= statement_timestamp() AND isfinite(c.next_check_at)
      AND c.followup_token IS NULL AND c.lease_until IS NULL
      AND c.completed_at IS NULL AND c.completion_evidence IS NULL
      AND c.reminder_count BETWEEN 0 AND 3
      AND k.status = 'awaiting_verification' AND k.resolved_at IS NULL
      AND k.issue_type IN ('delayed_delivery', 'pending_refund')
      AND k.resolution_evidence IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM public.business_events e
          WHERE e.event_key = 'followup:' || c.id || ':' || extract(epoch FROM c.next_check_at)
      )
    ORDER BY c.next_check_at, c.id
    LIMIT 1 FOR UPDATE OF c, k SKIP LOCKED;
    IF NOT FOUND THEN RETURN NULL; END IF;

    INSERT INTO public.business_events (id, event_type, event_key, payload)
    VALUES (event_id, 'FOLLOWUP_DUE',
        'followup:' || job.id || ':' || extract(epoch FROM job.next_check_at),
        jsonb_build_object(
            'message_type', 'FOLLOWUP_DUE', 'case_id', job.case_id,
            'correlation_id', event_id, 'sender', 'dispatcher', 'recipient', 'sentinel',
            'payload', jsonb_build_object('commitment_id', job.id, 'scheduled_for', job.next_check_at)
        ))
    ON CONFLICT (event_key) DO NOTHING;
    IF NOT FOUND THEN RETURN NULL; END IF;

    UPDATE public.commitments c
    SET followup_event_id = event_id,
        followup_snapshot = jsonb_build_object(
            'consumed', false,
            'schedule', jsonb_build_array(job.next_check_at, job.due_at, job.reminder_count),
            'subject', jsonb_build_array(k.issue_type, k.customer_id, k.order_id, k.payment_id)
        )
    FROM public.cases k WHERE c.id = job.id AND k.id = job.case_id;
    RETURN event_id;
END;
$$;

-- A matching authenticated delivery consumes its reservation once. Expiration
-- never enables replay. Recovery after a crash requires trusted reconciliation.
CREATE FUNCTION public.begin_followup(
    p_commitment_id uuid, p_case_id uuid, p_correlation_id uuid, p_scheduled_for timestamptz
)
RETURNS uuid
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog SET timezone = 'UTC' AS $$
DECLARE
    nonce uuid := gen_random_uuid();
BEGIN
    PERFORM 1 FROM public.commitments c
    JOIN public.cases k ON k.id = c.case_id
    JOIN public.business_events e ON e.id = c.followup_event_id
    WHERE c.id = p_commitment_id AND c.case_id = p_case_id
      AND c.next_check_at = p_scheduled_for AND p_scheduled_for <= statement_timestamp()
      AND c.followup_snapshot->'consumed' = 'false'::jsonb
      AND c.followup_snapshot->'subject' = jsonb_build_array(k.issue_type, k.customer_id, k.order_id, k.payment_id)
      AND c.followup_snapshot->'schedule' = jsonb_build_array(c.next_check_at, c.due_at, c.reminder_count)
      AND e.id = p_correlation_id AND e.event_type = 'FOLLOWUP_DUE'
      AND e.event_key = 'followup:' || c.id || ':' || extract(epoch FROM c.next_check_at)
      AND e.payload = jsonb_build_object(
          'message_type', 'FOLLOWUP_DUE', 'case_id', p_case_id,
          'correlation_id', p_correlation_id, 'sender', 'dispatcher', 'recipient', 'sentinel',
          'payload', jsonb_build_object('commitment_id', p_commitment_id, 'scheduled_for', p_scheduled_for)
      )
      AND k.status = 'awaiting_verification' AND k.resolved_at IS NULL
      AND k.issue_type IN ('delayed_delivery', 'pending_refund') AND k.resolution_evidence IS NULL
      AND c.status = 'pending' AND c.responsible_party = 'Sentinel'
      AND c.completed_at IS NULL AND c.completion_evidence IS NULL
      AND c.followup_token IS NULL AND c.lease_until IS NULL
    FOR UPDATE OF c, k;
    IF NOT FOUND THEN RETURN NULL; END IF;

    UPDATE public.commitments
    SET followup_snapshot = jsonb_set(followup_snapshot, '{consumed}', 'true'::jsonb),
        followup_token = nonce, lease_until = clock_timestamp() + interval '60 seconds'
    WHERE id = p_commitment_id AND followup_token IS NULL AND lease_until IS NULL;
    IF NOT FOUND THEN RETURN NULL; END IF;
    RETURN nonce;
END;
$$;

-- Unresolved path only. Never infer a successful settlement or close a case.
CREATE FUNCTION public.record_unresolved_followup(p_event uuid, p_token uuid)
RETURNS text
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog SET timezone = 'UTC' AS $$
DECLARE
    job public.commitments%ROWTYPE;
    ticket public.cases%ROWTYPE;
    checked_at timestamptz;
    escalate boolean;
    notice_key text;
BEGIN
    SELECT c.* INTO job
    FROM public.commitments c JOIN public.business_events e ON e.id = c.followup_event_id
    WHERE e.id = p_event AND e.event_type = 'FOLLOWUP_DUE'
      AND e.event_key = 'followup:' || c.id || ':' || extract(epoch FROM c.next_check_at)
      AND e.payload->>'case_id' = c.case_id::text
      AND e.payload->>'correlation_id' = p_event::text
      AND c.followup_token = p_token
      AND c.followup_snapshot->'consumed' = 'true'::jsonb
      AND c.followup_snapshot->'schedule' = jsonb_build_array(c.next_check_at, c.due_at, c.reminder_count)
      AND c.status = 'pending' AND c.responsible_party = 'Sentinel'
      AND c.completed_at IS NULL AND c.completion_evidence IS NULL
      AND c.reminder_count BETWEEN 0 AND 3
    FOR UPDATE OF c;
    IF NOT FOUND THEN RETURN 'stale'; END IF;

    SELECT * INTO ticket FROM public.cases
    WHERE id = job.case_id AND status = 'awaiting_verification'
      AND job.followup_snapshot->'subject' = jsonb_build_array(issue_type, customer_id, order_id, payment_id)
      AND resolved_at IS NULL AND resolution_evidence IS NULL
    FOR UPDATE;
    IF NOT FOUND THEN RETURN 'stale'; END IF;

    -- A payment or shipment may have settled during the external check.
    -- Lock the linked commerce rows and fail closed on ambiguous ownership.
    IF ticket.issue_type = 'pending_refund' THEN
        IF ticket.order_id IS NOT NULL THEN
            PERFORM 1 FROM public.orders WHERE id = ticket.order_id
                AND customer_id = ticket.customer_id FOR UPDATE;
            IF NOT FOUND THEN RETURN 'stale'; END IF;
        END IF;
        PERFORM 1 FROM public.payments
        WHERE id = ticket.payment_id AND customer_id = ticket.customer_id
          AND order_id IS NOT DISTINCT FROM ticket.order_id
          AND status = 'captured' AND refund_status = 'pending' AND refund_ref IS NULL
        FOR UPDATE;
        IF NOT FOUND THEN RETURN 'stale'; END IF;
    ELSIF ticket.issue_type = 'delayed_delivery' THEN
        PERFORM 1 FROM public.orders
        WHERE id = ticket.order_id AND customer_id = ticket.customer_id AND status = 'shipped'
        FOR UPDATE;
        IF NOT FOUND THEN RETURN 'stale'; END IF;
        PERFORM 1 FROM public.shipments WHERE order_id = ticket.order_id FOR UPDATE;
        IF NOT FOUND OR EXISTS (
            SELECT FROM public.shipments WHERE order_id = ticket.order_id
            AND (actual_delivery IS NOT NULL OR status IS DISTINCT FROM 'in_transit')
        ) THEN RETURN 'stale'; END IF;
    ELSE
        RETURN 'unsupported';
    END IF;

    checked_at := clock_timestamp();
    IF job.lease_until IS NULL OR job.lease_until <= checked_at
       OR job.next_check_at > checked_at THEN RETURN 'stale'; END IF;

    IF checked_at < job.due_at THEN
        UPDATE public.commitments SET next_check_at = job.due_at, lease_until = NULL,
            followup_token = NULL, followup_event_id = NULL, followup_snapshot = NULL
        WHERE id = job.id;
        RETURN 'scheduled';
    END IF;

    escalate := job.reminder_count = 3;
    notice_key := CASE WHEN escalate THEN 'sentinel:escalate:' || job.id
        ELSE 'sentinel:reminder:' || job.id || ':' || (job.reminder_count + 1) END;
    -- A key collision rolls the entire transition back, including the counter.
    INSERT INTO public.notifications (case_id, recipient, message, idempotency_key, status)
    VALUES (job.case_id, ticket.customer_id::text,
        CASE WHEN escalate THEN 'Your case has been escalated for review.'
             ELSE 'Your case is still awaiting verification. We will check again.' END,
        notice_key, 'pending');

    UPDATE public.commitments
    SET reminder_count = CASE WHEN escalate THEN 3 ELSE job.reminder_count + 1 END,
        status = CASE WHEN escalate THEN 'escalated' ELSE 'pending' END,
        next_check_at = checked_at + interval '60 seconds', lease_until = NULL,
        followup_token = NULL, followup_event_id = NULL, followup_snapshot = NULL
    WHERE id = job.id;
    IF escalate THEN
        UPDATE public.cases SET status = 'escalated' WHERE id = job.case_id;
        RETURN 'escalated';
    END IF;
    RETURN 'reminder';
END;
$$;

REVOKE ALL ON FUNCTION public.reserve_followup(), public.begin_followup(uuid, uuid, uuid, timestamptz),
    public.record_unresolved_followup(uuid, uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reserve_followup(), public.begin_followup(uuid, uuid, uuid, timestamptz),
    public.record_unresolved_followup(uuid, uuid) TO service_role;
-- Direct revokes alone cannot remove previously inherited EXECUTE.
DO $guard$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles client
        JOIN pg_roles reachable ON reachable.oid = client.oid
            OR pg_has_role(client.oid, reachable.oid, 'SET')
        CROSS JOIN unnest(ARRAY[
            'public.reserve_followup()'::regprocedure,
            'public.begin_followup(uuid,uuid,uuid,timestamptz)'::regprocedure,
            'public.record_unresolved_followup(uuid,uuid)'::regprocedure
        ]) AS f(oid)
        WHERE client.rolname IN ('anon','authenticated')
          AND has_function_privilege(reachable.oid, f.oid, 'EXECUTE')
    ) THEN
        RAISE EXCEPTION 'Client role can reach a scheduler function';
    END IF;
END;
$guard$;
COMMIT;
