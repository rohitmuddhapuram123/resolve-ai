-- Run with psql -X -v ON_ERROR_STOP=1 on the disposable local Phase 1 database.
-- Prerequisites: PostgreSQL 17+, base schema, security migration 001 and business_evidence.sql.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '15s';
SET LOCAL search_path = pg_catalog, pg_temp;

DO $check$
BEGIN
    IF current_database() !~ '^resolveai_evidence_[a-z0-9_]+$'
        OR inet_server_addr() IS NULL OR inet_server_addr() NOT IN ('127.0.0.1'::inet, '::1'::inet)
        OR current_setting('server_version_num')::integer < 170000 THEN
        RAISE EXCEPTION 'This check requires a disposable loopback PostgreSQL 17+ evidence database';
    END IF;
    IF NOT (SELECT relrowsecurity FROM pg_class WHERE oid = 'public.business_evidence'::regclass) THEN
        RAISE EXCEPTION 'Evidence ledger RLS is disabled';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_class c CROSS JOIN LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) acl
        WHERE c.oid = 'public.business_evidence'::regclass AND acl.grantee = 0
    ) OR EXISTS (
        SELECT 1 FROM pg_attribute a CROSS JOIN LATERAL aclexplode(a.attacl) acl
        WHERE a.attrelid = 'public.business_evidence'::regclass AND acl.grantee = 0
    ) OR EXISTS (
        SELECT 1 FROM pg_proc p
        CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) acl
        WHERE p.oid IN ('public.record_business_evidence(jsonb)'::regprocedure,
                        'public.read_business_subject(uuid,uuid,uuid)'::regprocedure,
                        'public.read_business_completion(uuid)'::regprocedure)
            AND acl.grantee = 0
    ) THEN
        RAISE EXCEPTION 'Evidence objects expose a PUBLIC grant';
    END IF;
    IF (SELECT count(*) FROM pg_proc
        WHERE oid IN ('public.record_business_evidence(jsonb)'::regprocedure,
                      'public.read_business_subject(uuid,uuid,uuid)'::regprocedure,
                      'public.read_business_completion(uuid)'::regprocedure)
            AND prosecdef AND proconfig @> ARRAY['search_path=pg_catalog, pg_temp']) <> 3 THEN
        RAISE EXCEPTION 'Evidence functions have an unexpected security context';
    END IF;
END;
$check$;

-- Everything below is disposable and rolls back. No fixture uses a hosted ID.
INSERT INTO public.customers (id, name, email)
VALUES ('f1000000-0000-4000-8000-000000000001', 'Evidence test', 'evidence-test@example.invalid');
INSERT INTO public.payments (id, customer_id, transaction_ref, amount, status, refund_status)
VALUES ('f1000000-0000-4000-8000-000000000002', 'f1000000-0000-4000-8000-000000000001',
    'isolated-evidence-test', 19.20, 'captured', 'none');
CREATE TEMP TABLE evidence_fixture (kind text PRIMARY KEY, value jsonb NOT NULL);
INSERT INTO evidence_fixture
SELECT kind, jsonb_build_object(
    'id', 'f1000000-0000-4000-8000-00000000001' || offset_no, 'kind', kind,
    'customer_id', 'f1000000-0000-4000-8000-000000000001',
    'subject_id', 'f1000000-0000-4000-8000-000000000002',
    'occurred_at', occurred_at, 'synthetic', true, 'order_id', NULL,
    'amount', '19.20', 'currency', 'INR', 'action_id', action_id, 'reference', reference)
FROM (VALUES
    ('PAYMENT_CAPTURED', '1', '2025-01-01T00:00:00Z', NULL::text, NULL::text),
    ('REFUND_AUTHORIZED', '2', '2025-01-01T00:01:00Z', NULL, NULL),
    ('REFUND_SETTLED', '3', '2025-01-01T00:03:00Z',
        'f1000000-0000-4000-8000-000000000004', 'f1000000-0000-4000-8000-000000000005')
) AS f(kind, offset_no, occurred_at, action_id, reference);
GRANT SELECT ON evidence_fixture TO service_role;

SET LOCAL ROLE service_role;
DO $check$
DECLARE
    fact jsonb;
    fact_kind text;
BEGIN
    FOREACH fact_kind IN ARRAY ARRAY['PAYMENT_CAPTURED', 'REFUND_AUTHORIZED'] LOOP
        SELECT f.value INTO STRICT fact FROM pg_temp.evidence_fixture f WHERE f.kind = fact_kind;
        IF public.record_business_evidence(fact) IS DISTINCT FROM (fact->>'id')::uuid
            OR public.record_business_evidence(fact) IS DISTINCT FROM (fact->>'id')::uuid THEN
            RAISE EXCEPTION 'Evidence write or replay returned a wrong UUID';
        END IF;
        BEGIN
            PERFORM public.record_business_evidence(fact || jsonb_build_object('amount', '19.21'));
            RAISE EXCEPTION 'Same UUID accepted conflicting content';
        EXCEPTION WHEN unique_violation THEN NULL;
        END;
        BEGIN
            PERFORM public.record_business_evidence(fact || jsonb_build_object('id', gen_random_uuid()));
            RAISE EXCEPTION 'Natural key accepted a different evidence UUID';
        EXCEPTION WHEN unique_violation THEN NULL;
        END;
    END LOOP;
    BEGIN
        PERFORM 1 FROM public.business_evidence;
        RAISE EXCEPTION 'Service role can read the ledger directly';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    IF public.read_business_completion('f1000000-0000-4000-8000-000000000004') IS NOT NULL THEN
        RAISE EXCEPTION 'Completion exists before the accepted action';
    END IF;
    IF public.read_business_subject('f1000000-0000-4000-8000-000000000001',
            'f1000000-0000-4000-8000-000000000002', NULL)->'authorization'->>'kind'
            IS DISTINCT FROM 'REFUND_AUTHORIZED' THEN
        RAISE EXCEPTION 'Payment snapshot is missing refund authorization';
    END IF;
END;
$check$;
RESET ROLE;

INSERT INTO public.cases (id, customer_id, payment_id, issue_type, description, status)
VALUES ('f1000000-0000-4000-8000-000000000003', 'f1000000-0000-4000-8000-000000000001',
    'f1000000-0000-4000-8000-000000000002', 'payment_mismatch', 'Isolated check', 'awaiting_verification');
INSERT INTO public.agent_actions (id, case_id, agent_name, action_type, idempotency_key,
    request_data, result_data, status)
VALUES ('f1000000-0000-4000-8000-000000000004', 'f1000000-0000-4000-8000-000000000003',
    'nexus', 'simulated_refund', 'simulated_refund:f1000000-0000-4000-8000-000000000002',
    '{"subject_id":"f1000000-0000-4000-8000-000000000002","amount":"19.20","currency":"INR"}',
    '{"reference":"f1000000-0000-4000-8000-000000000005","accepted_at":"2025-01-01T00:02:00Z"}', 'accepted');
UPDATE public.payments SET refund_status = 'settled', refund_ref = 'f1000000-0000-4000-8000-000000000005'
WHERE id = 'f1000000-0000-4000-8000-000000000002';

SET LOCAL ROLE service_role;
DO $check$
DECLARE
    fact jsonb;
BEGIN
    SELECT value INTO STRICT fact FROM pg_temp.evidence_fixture WHERE kind = 'REFUND_SETTLED';
    BEGIN
        PERFORM public.record_business_evidence(fact || jsonb_build_object('reference', gen_random_uuid()));
        RAISE EXCEPTION 'Action accepted the wrong completion reference';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    IF public.record_business_evidence(fact) IS DISTINCT FROM (fact->>'id')::uuid THEN
        RAISE EXCEPTION 'Settlement write returned a wrong UUID';
    END IF;
    -- The stable read needs a new statement snapshot after the append.
    IF public.read_business_completion((fact->>'action_id')::uuid)->>'id' IS DISTINCT FROM fact->>'id' THEN
        RAISE EXCEPTION 'Action-bound completion was not returned';
    END IF;
    BEGIN
        PERFORM public.record_business_evidence(fact || jsonb_build_object('id', gen_random_uuid()));
        RAISE EXCEPTION 'Action accepted a different completion UUID';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
END;
$check$;
RESET ROLE;

DO $check$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF has_table_privilege(role_name, 'public.business_evidence',
                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
            OR has_any_column_privilege(role_name, 'public.business_evidence', 'SELECT,INSERT,UPDATE,REFERENCES')
            OR has_function_privilege(role_name, 'public.record_business_evidence(jsonb)', 'EXECUTE')
            OR has_function_privilege(role_name, 'public.read_business_subject(uuid,uuid,uuid)', 'EXECUTE')
            OR has_function_privilege(role_name, 'public.read_business_completion(uuid)', 'EXECUTE') THEN
            RAISE EXCEPTION 'Client role has evidence privileges';
        END IF;
    END LOOP;
    IF (SELECT status FROM public.cases WHERE id = 'f1000000-0000-4000-8000-000000000003')
        IS DISTINCT FROM 'awaiting_verification' THEN
        RAISE EXCEPTION 'Evidence ingestion changed case status';
    END IF;
END;
$check$;
ROLLBACK;

DO $check$
BEGIN
    IF EXISTS (SELECT FROM public.business_evidence WHERE customer_id = 'f1000000-0000-4000-8000-000000000001')
        OR EXISTS (SELECT FROM public.customers WHERE id = 'f1000000-0000-4000-8000-000000000001') THEN
        RAISE EXCEPTION 'Disposable evidence fixtures survived rollback';
    END IF;
END;
$check$;
