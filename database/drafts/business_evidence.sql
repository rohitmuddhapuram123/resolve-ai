-- Unnumbered Phase 1 draft. Validate with the base schema and 001 before promotion.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE public.business_evidence (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('PAYMENT_CAPTURED', 'REFUND_AUTHORIZED', 'REFUND_SETTLED', 'DELIVERY_CONFIRMED')),
    customer_id uuid NOT NULL REFERENCES public.customers(id),
    subject_id uuid NOT NULL,
    occurred_at timestamptz NOT NULL CHECK (isfinite(occurred_at)),
    synthetic boolean NOT NULL CHECK (synthetic),
    order_id uuid REFERENCES public.orders(id),
    amount numeric,
    currency text,
    action_id uuid REFERENCES public.agent_actions(id),
    reference uuid,
    CHECK (id <> '00000000-0000-0000-0000-000000000000'
        AND subject_id <> '00000000-0000-0000-0000-000000000000'
        AND customer_id <> '00000000-0000-0000-0000-000000000000'),
    CHECK (CASE WHEN kind = 'DELIVERY_CONFIRMED' THEN
            order_id IS NOT NULL AND amount IS NULL AND currency IS NULL
        ELSE amount IS NOT NULL AND amount > 0 AND amount < 10000000000
            AND amount = round(amount, 2) AND currency IS NOT NULL AND currency ~ '^[A-Z]{3}$' END),
    CHECK (kind NOT IN ('REFUND_AUTHORIZED', 'REFUND_SETTLED') OR order_id IS NULL),
    CHECK (CASE WHEN kind IN ('REFUND_SETTLED', 'DELIVERY_CONFIRMED') THEN
            action_id IS NOT NULL AND reference IS NOT NULL
            AND reference <> '00000000-0000-0000-0000-000000000000'
        ELSE action_id IS NULL AND reference IS NULL END)
);
CREATE UNIQUE INDEX business_evidence_payment_fact
    ON public.business_evidence (subject_id, kind) WHERE action_id IS NULL;
CREATE UNIQUE INDEX business_evidence_action_completion
    ON public.business_evidence (action_id) WHERE action_id IS NOT NULL;
ALTER TABLE public.business_evidence ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.business_evidence FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.record_business_evidence(p_evidence jsonb)
RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET timezone = 'UTC' AS $$
DECLARE
    fact public.business_evidence;
    prior public.business_evidence;
    capture public.business_evidence;
    payment public.payments;
    accepted record;
    inserted_id uuid;
BEGIN
    IF jsonb_typeof(p_evidence) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Invalid evidence record' USING ERRCODE = '23514';
    END IF;
    IF NOT (p_evidence ?& ARRAY['id','kind','customer_id','subject_id','occurred_at','synthetic',
            'order_id','amount','currency','action_id','reference'])
       OR (SELECT count(*) FROM jsonb_object_keys(p_evidence)) <> 11
       OR p_evidence->'synthetic' IS DISTINCT FROM 'true'::jsonb
       OR coalesce(p_evidence->>'occurred_at', '') !~ 'T.*(Z|[+-][0-9]{2}:[0-9]{2})$' THEN
        RAISE EXCEPTION 'Invalid evidence record' USING ERRCODE = '23514';
    END IF;
    SELECT * INTO fact FROM jsonb_populate_record(NULL::public.business_evidence, p_evidence);
    IF fact.id IS NULL OR fact.kind IS NULL OR fact.occurred_at IS NULL
        OR NOT isfinite(fact.occurred_at) OR fact.occurred_at > clock_timestamp() THEN
        RAISE EXCEPTION 'Invalid evidence observation' USING ERRCODE = '23514';
    END IF;

    -- Use one snapshot for both identities so an exact replay cannot be
    -- misclassified if the original insert commits during this lookup.
    SELECT e.* INTO prior FROM public.business_evidence e
    WHERE e.id = fact.id
        OR (e.action_id IS NULL AND fact.action_id IS NULL AND e.kind = fact.kind AND e.subject_id = fact.subject_id)
        OR e.action_id = fact.action_id
    ORDER BY (e.id = fact.id) DESC
    LIMIT 1;
    IF FOUND THEN
        IF prior IS NOT DISTINCT FROM fact THEN RETURN fact.id; END IF;
        RAISE EXCEPTION 'Evidence identity conflict' USING ERRCODE = '23505';
    END IF;

    -- Refund closure takes payment before case. Take the same lock before
    -- reading acceptance provenance through this legacy evidence entry point.
    IF fact.kind = 'REFUND_SETTLED' THEN
        PERFORM FROM public.payments WHERE id = fact.subject_id FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Capture is unconfirmed' USING ERRCODE = '23514';
        END IF;
    END IF;

    IF fact.kind IN ('REFUND_SETTLED', 'DELIVERY_CONFIRMED') THEN
        -- The action acceptance writer supplies these typed provenance fields.
        SELECT c.customer_id, c.payment_id, c.order_id, c.issue_type, c.status AS case_status,
            a.action_type, a.request_data, a.result_data
        INTO accepted
        FROM public.cases c JOIN public.agent_actions a ON a.case_id = c.id
        WHERE a.id = fact.action_id AND a.status = 'accepted' AND a.agent_name = 'nexus'
            AND a.idempotency_key = a.action_type || ':' || fact.subject_id::text
            AND c.resolved_at IS NULL AND c.resolution_evidence IS NULL
        FOR SHARE OF c, a;
        IF NOT FOUND OR accepted.case_status IS DISTINCT FROM 'awaiting_verification'
            OR accepted.customer_id IS DISTINCT FROM fact.customer_id
            OR accepted.order_id IS DISTINCT FROM fact.order_id
            OR accepted.request_data->>'subject_id' IS DISTINCT FROM fact.subject_id::text
            OR accepted.result_data->>'reference' IS DISTINCT FROM fact.reference::text
            OR coalesce(accepted.result_data->>'accepted_at', '') !~ 'T.*(Z|[+-][0-9]{2}:[0-9]{2})$' THEN
            RAISE EXCEPTION 'Accepted action does not bind this evidence' USING ERRCODE = '23514';
        END IF;
        IF NOT isfinite((accepted.result_data->>'accepted_at')::timestamptz)
            OR (accepted.result_data->>'accepted_at')::timestamptz > fact.occurred_at THEN
            RAISE EXCEPTION 'Completion precedes action acceptance' USING ERRCODE = '23514';
        END IF;
    END IF;

    IF fact.kind = 'DELIVERY_CONFIRMED' THEN
        IF accepted.action_type IS DISTINCT FROM 'simulated_logistics_ticket'
            OR accepted.issue_type IS DISTINCT FROM 'delayed_delivery' THEN
            RAISE EXCEPTION 'Delivery requires an accepted logistics action' USING ERRCODE = '23514';
        END IF;
        PERFORM 1 FROM public.orders o JOIN public.shipments s ON s.order_id = o.id
        WHERE s.id = fact.subject_id AND o.id = fact.order_id AND o.customer_id = fact.customer_id
            AND s.status = 'delivered' AND s.actual_delivery = fact.occurred_at
        FOR SHARE OF o, s;
        IF NOT FOUND THEN RAISE EXCEPTION 'Delivery is unconfirmed' USING ERRCODE = '23514'; END IF;
    ELSE
        IF fact.order_id IS NOT NULL THEN
            PERFORM 1 FROM public.orders WHERE id = fact.order_id AND customer_id = fact.customer_id FOR SHARE;
            IF NOT FOUND THEN RAISE EXCEPTION 'Payment order ownership mismatch' USING ERRCODE = '23514'; END IF;
        END IF;
        SELECT * INTO payment FROM public.payments p
        WHERE p.id = fact.subject_id AND p.customer_id = fact.customer_id
            AND p.order_id IS NOT DISTINCT FROM fact.order_id AND p.amount = fact.amount
            AND p.status = 'captured'
        FOR SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'Capture is unconfirmed' USING ERRCODE = '23514'; END IF;
        IF fact.kind IN ('REFUND_AUTHORIZED', 'REFUND_SETTLED') THEN
            SELECT * INTO capture FROM public.business_evidence
            WHERE kind = 'PAYMENT_CAPTURED' AND action_id IS NULL AND subject_id = fact.subject_id
                AND customer_id = fact.customer_id AND order_id IS NULL AND occurred_at <= fact.occurred_at
                AND amount = fact.amount AND currency = fact.currency;
            IF NOT FOUND THEN RAISE EXCEPTION 'Refund has no matching capture' USING ERRCODE = '23514'; END IF;
        END IF;
        IF fact.kind = 'REFUND_AUTHORIZED'
            AND (payment.refund_status IS DISTINCT FROM 'none' OR payment.refund_ref IS NOT NULL) THEN
            RAISE EXCEPTION 'Refund already started or unconfirmed' USING ERRCODE = '23514';
        ELSIF fact.kind = 'REFUND_SETTLED' THEN
            IF accepted.action_type IS DISTINCT FROM 'simulated_refund'
                OR accepted.issue_type IS DISTINCT FROM 'payment_mismatch'
                OR accepted.payment_id IS DISTINCT FROM fact.subject_id
                OR (accepted.request_data->>'amount')::numeric IS DISTINCT FROM fact.amount
                OR accepted.request_data->>'currency' IS DISTINCT FROM fact.currency
                OR payment.refund_status IS DISTINCT FROM 'settled'
                OR payment.refund_ref IS DISTINCT FROM fact.reference::text THEN
                RAISE EXCEPTION 'Refund settlement is unconfirmed' USING ERRCODE = '23514';
            END IF;
            PERFORM 1 FROM public.business_evidence
            WHERE kind = 'REFUND_AUTHORIZED' AND action_id IS NULL AND subject_id = fact.subject_id
                AND customer_id = fact.customer_id AND occurred_at >= capture.occurred_at
                AND occurred_at <= (accepted.result_data->>'accepted_at')::timestamptz
                AND amount = fact.amount AND currency = fact.currency;
            IF NOT FOUND THEN RAISE EXCEPTION 'Settlement has no matching authorization' USING ERRCODE = '23514'; END IF;
        END IF;
    END IF;

    INSERT INTO public.business_evidence SELECT (fact).*
    ON CONFLICT DO NOTHING RETURNING id INTO inserted_id;
    IF FOUND THEN RETURN inserted_id; END IF;
    SELECT * INTO prior FROM public.business_evidence WHERE id = fact.id;
    IF FOUND AND prior IS NOT DISTINCT FROM fact THEN RETURN fact.id; END IF;
    RAISE EXCEPTION 'Evidence identity conflict' USING ERRCODE = '23505';
END;
$$;

CREATE FUNCTION public.read_business_subject(p_customer_id uuid, p_payment_id uuid, p_shipment_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET timezone = 'UTC' AS $$
    SELECT CASE
        WHEN p_payment_id IS NOT NULL AND p_shipment_id IS NULL THEN (
            SELECT jsonb_build_object(
                'read_at', statement_timestamp(),
                'payment', jsonb_build_object('id', p.id, 'customer_id', p.customer_id, 'order_id', p.order_id,
                    'status', p.status, 'amount', p.amount, 'refund_status', p.refund_status,
                    'has_refund_reference', p.refund_ref IS NOT NULL),
                'order', CASE WHEN o.id IS NOT NULL THEN jsonb_build_object('id', o.id, 'customer_id', o.customer_id) END,
                'capture', to_jsonb(capture), 'authorization', to_jsonb(approval))
            FROM public.payments p LEFT JOIN public.orders o ON o.id = p.order_id
            LEFT JOIN public.business_evidence capture ON capture.subject_id = p.id
                AND capture.kind = 'PAYMENT_CAPTURED' AND capture.action_id IS NULL
            LEFT JOIN public.business_evidence approval ON approval.subject_id = p.id
                AND approval.kind = 'REFUND_AUTHORIZED' AND approval.action_id IS NULL
            WHERE p.id = p_payment_id AND p.customer_id = p_customer_id
        )
        WHEN p_shipment_id IS NOT NULL AND p_payment_id IS NULL THEN (
            SELECT jsonb_build_object(
                'shipment', jsonb_build_object('id', s.id, 'order_id', s.order_id, 'status', s.status,
                    'expected_delivery', s.expected_delivery, 'actual_delivery', s.actual_delivery),
                'order', jsonb_build_object('id', o.id, 'customer_id', o.customer_id))
            FROM public.shipments s JOIN public.orders o ON o.id = s.order_id
            WHERE s.id = p_shipment_id AND o.customer_id = p_customer_id
        )
    END;
$$;

CREATE FUNCTION public.read_business_completion(p_action_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET timezone = 'UTC' AS $$
    SELECT to_jsonb(e)
    FROM public.business_evidence e
    WHERE e.action_id = p_action_id AND (
        (e.kind = 'REFUND_SETTLED' AND EXISTS (
            SELECT 1 FROM public.payments p
            WHERE p.id = e.subject_id AND p.customer_id = e.customer_id AND p.order_id IS NULL
                AND p.status = 'captured' AND p.refund_status = 'settled'
                AND p.refund_ref = e.reference::text AND p.amount = e.amount
        )) OR (e.kind = 'DELIVERY_CONFIRMED' AND EXISTS (
            SELECT 1 FROM public.shipments s JOIN public.orders o ON o.id = s.order_id
            WHERE s.id = e.subject_id AND o.id = e.order_id AND o.customer_id = e.customer_id
                AND s.status = 'delivered' AND s.actual_delivery = e.occurred_at
        ))
    )
    UNION ALL
    SELECT jsonb_build_object('status', 'pending', 'action_id', a.id,
        'reference', p.refund_ref, 'customer_id', p.customer_id, 'subject_id', p.id, 'order_id', NULL)
    FROM public.agent_actions a
    JOIN public.cases c ON c.id = a.case_id
    JOIN public.payments p ON p.id = c.payment_id AND p.customer_id = c.customer_id
    WHERE a.id = p_action_id AND a.agent_name = 'nexus' AND a.action_type = 'simulated_refund'
        AND a.status = 'accepted' AND c.status = 'awaiting_verification'
        AND c.issue_type = 'payment_mismatch' AND c.order_id IS NULL AND p.order_id IS NULL
        AND p.status = 'captured' AND p.refund_status = 'pending' AND p.refund_ref IS NOT NULL
        AND a.idempotency_key = 'simulated_refund:' || p.id::text
        AND a.request_data->>'subject_id' = p.id::text AND a.result_data->>'reference' = p.refund_ref
        AND (a.request_data->>'amount')::numeric = p.amount AND a.request_data->>'currency' = 'INR';
$$;

REVOKE ALL ON FUNCTION public.record_business_evidence(jsonb),
    public.read_business_subject(uuid, uuid, uuid), public.read_business_completion(uuid)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_business_evidence(jsonb),
    public.read_business_subject(uuid, uuid, uuid), public.read_business_completion(uuid)
    TO service_role;

DO $guard$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles client JOIN pg_roles reachable ON reachable.oid = client.oid
            OR pg_has_role(client.oid, reachable.oid, 'SET')
        WHERE client.rolname IN ('anon', 'authenticated', 'service_role')
          AND (
            has_table_privilege(reachable.oid, 'public.business_evidence',
                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
            OR has_any_column_privilege(reachable.oid, 'public.business_evidence',
                'SELECT,INSERT,UPDATE,REFERENCES')
          )
    ) OR EXISTS (
        SELECT 1 FROM pg_roles client JOIN pg_roles reachable ON reachable.oid = client.oid
            OR pg_has_role(client.oid, reachable.oid, 'SET')
        CROSS JOIN unnest(ARRAY[
            'public.record_business_evidence(jsonb)'::regprocedure,
            'public.read_business_subject(uuid,uuid,uuid)'::regprocedure,
            'public.read_business_completion(uuid)'::regprocedure
        ]) AS f(oid)
        WHERE client.rolname IN ('anon', 'authenticated')
          AND has_function_privilege(reachable.oid, f.oid, 'EXECUTE')
    ) THEN
        RAISE EXCEPTION 'Unexpected evidence privilege';
    END IF;
END;
$guard$;
COMMIT;
