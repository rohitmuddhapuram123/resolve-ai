-- Keep the recovered signatures, but prevent service-role direct access to
-- their private invoker helpers. Only these reviewed entry points elevate.
BEGIN;
ALTER FUNCTION public.claim_band_outbox(timestamptz) SECURITY DEFINER;
ALTER FUNCTION public.claim_uncertain_band_outbox(timestamptz) SECURITY DEFINER;
ALTER FUNCTION public.begin_band_send(uuid,uuid,timestamptz) SECURITY DEFINER;
ALTER FUNCTION public.finish_band_dispatch(uuid,text,uuid,text,uuid,text,uuid,timestamptz) SECURITY DEFINER;
ALTER FUNCTION public.begin_followup(uuid,uuid,uuid,timestamptz,uuid,uuid) SECURITY DEFINER;
ALTER FUNCTION public.claim_expired_followup() SECURITY DEFINER;
ALTER FUNCTION public.finish_unverified_followup(uuid,uuid,uuid,text,text,text,integer,text,timestamptz) SECURITY DEFINER;
-- Keep the scheduler RPC, but only allow the bound lane in this candidate.
CREATE OR REPLACE FUNCTION public.reserve_followup()
RETURNS uuid LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog SET timezone='UTC' AS $$
    SELECT private.reserve_bound_followup()
$$;
-- The historical case-first functions remain available for their isolated
-- legacy schema tests; the recovered worker role cannot reach either entry.
REVOKE ALL ON FUNCTION public.begin_followup(uuid,uuid,uuid,timestamptz),
    public.record_unresolved_followup(uuid,uuid) FROM PUBLIC,anon,authenticated,service_role;
REVOKE SELECT ON private.band_participants FROM service_role;
REVOKE USAGE ON SCHEMA private FROM PUBLIC,anon,authenticated,service_role;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA private FROM PUBLIC,anon,authenticated,service_role;
REVOKE ALL ON FUNCTION public.payment_followup_admit(jsonb,uuid,uuid,uuid,uuid,uuid,timestamptz),
    public.payment_simulate_settlement(jsonb,uuid,uuid,timestamptz) FROM PUBLIC,anon,authenticated,service_role;
GRANT EXECUTE ON FUNCTION public.payment_followup_admit(jsonb,uuid,uuid,uuid,uuid,uuid,timestamptz),
    public.payment_simulate_settlement(jsonb,uuid,uuid,timestamptz) TO service_role;
CREATE FUNCTION private.assert_recovered_worker_privileges()
RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE
    allowed oid[]:=ARRAY[
        'public.record_business_evidence(jsonb)'::regprocedure,
        'public.read_business_subject(uuid,uuid,uuid)'::regprocedure,
        'public.read_business_completion(uuid)'::regprocedure,
        'public.claim_band_outbox(timestamptz)'::regprocedure,
        'public.claim_uncertain_band_outbox(timestamptz)'::regprocedure,
        'public.begin_band_send(uuid,uuid,timestamptz)'::regprocedure,
        'public.finish_band_dispatch(uuid,text,uuid,text,uuid,text,uuid,timestamptz)'::regprocedure,
        'public.reserve_followup()'::regprocedure,
        'public.begin_followup(uuid,uuid,uuid,timestamptz,uuid,uuid)'::regprocedure,
        'public.claim_expired_followup()'::regprocedure,
        'public.finish_unverified_followup(uuid,uuid,uuid,text,text,text,integer,text,timestamptz)'::regprocedure,
        'public.claim_atlas_payment_event(jsonb,text,uuid,uuid,uuid,integer)'::regprocedure,
        'public.get_atlas_payment_case(text,text,uuid)'::regprocedure,
        'public.finish_atlas_payment_event(text,text,uuid,text,uuid,uuid,text)'::regprocedure,
        'public.admit_nexus_payment_delivery(jsonb,uuid,uuid,uuid,uuid,uuid)'::regprocedure,
        'public.admit_payment_lifecycle_delivery(jsonb,uuid,uuid,uuid,jsonb)'::regprocedure,
        'public.read_closed_payment_outcome(uuid)'::regprocedure,
        'public.claim_payment_outcome_retention(uuid,uuid,text,text,uuid)'::regprocedure,
        'public.finish_payment_outcome_retention(uuid,uuid,text)'::regprocedure,
        'public.payment_followup_admit(jsonb,uuid,uuid,uuid,uuid,uuid,timestamptz)'::regprocedure,
        'public.payment_simulate_settlement(jsonb,uuid,uuid,timestamptz)'::regprocedure,
        'public.payment_check_scope(jsonb,uuid)'::regprocedure,
        'public.payment_memory_take(jsonb,uuid,text)'::regprocedure,
        'public.payment_worker_step(jsonb,text,uuid)'::regprocedure
    ];
    caller record;
    target record;
BEGIN
    -- Include each role itself (effective inherited permissions) and every
    -- reachable SET ROLE target (including NOINHERIT grants).
    FOR caller IN
        SELECT client.rolname AS client, reachable.oid AS role_id, reachable.rolname AS reachable
        FROM pg_roles client CROSS JOIN pg_roles reachable
        WHERE client.rolname IN ('anon','authenticated','service_role')
          AND (client.oid=reachable.oid OR pg_has_role(client.oid,reachable.oid,'SET'))
    LOOP
        IF has_schema_privilege(caller.role_id,'private','USAGE,CREATE') THEN
            RAISE EXCEPTION 'Role % via % can access private schema',caller.client,caller.reachable
                USING ERRCODE='42501';
        END IF;
        FOR target IN
            SELECT p.oid, n.nspname, p.proacl, p.proowner
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='private' OR (n.nspname='public' AND NOT EXISTS (
                SELECT FROM pg_depend d WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid
                    AND d.refclassid='pg_extension'::regclass AND d.deptype='e'))
        LOOP
            IF EXISTS (SELECT FROM aclexplode(coalesce(target.proacl,acldefault('f',target.proowner))) acl
                      WHERE acl.grantee=0 AND acl.privilege_type='EXECUTE')
                OR (has_function_privilege(caller.role_id,target.oid,'EXECUTE')
                    AND (target.nspname='private' OR caller.client<>'service_role' OR NOT target.oid=ANY(allowed))) THEN
                RAISE EXCEPTION 'Unexpected EXECUTE on % for % via %',
                    target.oid::regprocedure,caller.client,caller.reachable USING ERRCODE='42501';
            END IF;
        END LOOP;
    END LOOP;
    IF EXISTS (SELECT FROM unnest(allowed) rpc
        WHERE NOT has_function_privilege('service_role',rpc,'EXECUTE')
            OR NOT EXISTS (SELECT FROM pg_proc p WHERE p.oid=rpc AND p.prosecdef
                AND EXISTS (SELECT FROM unnest(p.proconfig) setting
                    WHERE setting IN ('search_path=pg_catalog','search_path=pg_catalog, pg_temp')))) THEN
        RAISE EXCEPTION 'Recovered worker RPC grant or search path mismatch' USING ERRCODE='42501';
    END IF;
END $$;
REVOKE ALL ON FUNCTION private.assert_recovered_worker_privileges() FROM PUBLIC,anon,authenticated,service_role;
SELECT private.assert_recovered_worker_privileges();
COMMIT;
