-- Unnumbered consumer draft. Requires Sarvani's frozen private enqueue helper.
-- These functions are called inside the business finish transactions by their owner.
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $dependency$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_proc
        WHERE oid = to_regprocedure('private.enqueue_band_event(uuid,text,text,uuid,uuid,uuid,text,jsonb,text,uuid,text)')
            AND prokind = 'f' AND prorettype = 'uuid'::regtype AND NOT proretset
            AND proargnames = ARRAY['p_event_id', 'p_deployment_id', 'p_band_authority', 'p_room_id',
                'p_sender_id', 'p_recipient_id', 'p_message_type', 'p_source_identity',
                'p_event_key', 'p_dispatch_id', 'p_content']
    ) THEN
        RAISE EXCEPTION 'Install the frozen private.enqueue_band_event contract before these callers';
    END IF;
END;
$dependency$;

CREATE FUNCTION private.enqueue_atlas_investigation(
    p_event_id uuid, p_deployment_id text, p_band_authority text, p_room_id uuid,
    p_atlas_id uuid, p_nexus_id uuid, p_source_event_key text, p_dispatch_id uuid, p_content text
)
RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF p_source_event_key IS NULL OR length(p_source_event_key) NOT BETWEEN 1 AND 160
        OR btrim(p_source_event_key) = '' OR p_dispatch_id IS NULL THEN
        RAISE EXCEPTION 'Incomplete Atlas dispatch provenance' USING ERRCODE = '23514';
    END IF;
    RETURN private.enqueue_band_event(
        p_event_id => p_event_id,
        p_deployment_id => p_deployment_id,
        p_band_authority => p_band_authority,
        p_room_id => p_room_id,
        p_sender_id => p_atlas_id,
        p_recipient_id => p_nexus_id,
        p_message_type => 'INVESTIGATE_CASE',
        p_source_identity => jsonb_build_object('event_key', p_source_event_key),
        p_event_key => 'band:INVESTIGATE_CASE:' || p_dispatch_id::text,
        p_dispatch_id => p_dispatch_id,
        p_content => p_content
    );
END;
$$;

CREATE FUNCTION private.enqueue_nexus_resolution(
    p_event_id uuid, p_deployment_id text, p_band_authority text, p_room_id uuid,
    p_nexus_id uuid, p_atlas_id uuid, p_inbound_message_id uuid, p_dispatch_id uuid,
    p_content text, p_monitor_event_id uuid DEFAULT NULL, p_sentinel_id uuid DEFAULT NULL,
    p_monitor_event_key text DEFAULT NULL, p_monitor_content text DEFAULT NULL
)
RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    resolution jsonb := p_content::jsonb;
    monitor jsonb := p_monitor_content::jsonb;
    resolution_id uuid;
    action_id uuid;
    promised_action text;
BEGIN
    IF p_inbound_message_id IS NULL OR p_dispatch_id IS NULL
        OR jsonb_typeof(resolution) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Incomplete Nexus dispatch provenance' USING ERRCODE = '23514';
    END IF;
    IF resolution->'payload'->>'status' = 'awaiting_verification' THEN
        IF resolution->'payload'->>'reason' IS DISTINCT FROM 'simulated_action_accepted'
            OR p_monitor_event_id IS NULL OR p_sentinel_id IS NULL OR p_monitor_event_key IS NULL
            OR jsonb_typeof(monitor) IS DISTINCT FROM 'object'
            OR monitor->>'case_id' IS DISTINCT FROM resolution->>'case_id'
            OR monitor->>'correlation_id' IS DISTINCT FROM resolution->>'correlation_id'
            OR monitor->'payload'->>'action_id' IS DISTINCT FROM resolution->'payload'->>'action_id'
            OR monitor->'payload'->>'action_type' IS DISTINCT FROM resolution->'payload'->>'action_type' THEN
            RAISE EXCEPTION 'Accepted resolution requires its matching commitment' USING ERRCODE = '23514';
        END IF;
        action_id := (monitor->'payload'->>'action_id')::uuid;
        promised_action := monitor->'payload'->>'promised_action';
        IF action_id IS NULL OR promised_action IS NULL THEN
            RAISE EXCEPTION 'Commitment identity is missing' USING ERRCODE = '23514';
        END IF;
    ELSIF num_nonnulls(p_monitor_event_id, p_sentinel_id, p_monitor_event_key, p_monitor_content) <> 0 THEN
        RAISE EXCEPTION 'Resolution cannot enqueue an unrelated commitment' USING ERRCODE = '23514';
    END IF;

    resolution_id := private.enqueue_band_event(
        p_event_id => p_event_id,
        p_deployment_id => p_deployment_id,
        p_band_authority => p_band_authority,
        p_room_id => p_room_id,
        p_sender_id => p_nexus_id,
        p_recipient_id => p_atlas_id,
        p_message_type => 'RESOLUTION_RESULT',
        p_source_identity => jsonb_build_object('inbound_message_id', p_inbound_message_id::text),
        p_event_key => 'band:RESOLUTION_RESULT:' || p_dispatch_id::text,
        p_dispatch_id => p_dispatch_id,
        p_content => p_content
    );
    IF action_id IS NOT NULL THEN
        PERFORM private.enqueue_band_event(
            p_event_id => p_monitor_event_id,
            p_deployment_id => p_deployment_id,
            p_band_authority => p_band_authority,
            p_room_id => p_room_id,
            p_sender_id => p_nexus_id,
            p_recipient_id => p_sentinel_id,
            p_message_type => 'MONITOR_COMMITMENT',
            p_source_identity => jsonb_build_object('action_id', action_id::text, 'promised_action', promised_action),
            p_event_key => p_monitor_event_key,
            p_dispatch_id => NULL::uuid,
            p_content => p_monitor_content
        );
    END IF;
    -- P7501 propagates from either enqueue and aborts the business finish.
    RETURN resolution_id;
END;
$$;

REVOKE ALL ON FUNCTION private.enqueue_atlas_investigation(uuid, text, text, uuid, uuid, uuid, text, uuid, text),
    private.enqueue_nexus_resolution(uuid, text, text, uuid, uuid, uuid, uuid, uuid, text, uuid, uuid, text, text)
    FROM PUBLIC, anon, authenticated, service_role;

DO $privileges$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles client JOIN pg_roles reachable ON reachable.oid = client.oid
            OR pg_has_role(client.oid, reachable.oid, 'SET')
        CROSS JOIN unnest(ARRAY[
            'private.enqueue_atlas_investigation(uuid,text,text,uuid,uuid,uuid,text,uuid,text)'::regprocedure,
            'private.enqueue_nexus_resolution(uuid,text,text,uuid,uuid,uuid,uuid,uuid,text,uuid,uuid,text,text)'::regprocedure
        ]) AS f(oid)
        WHERE client.rolname IN ('anon', 'authenticated', 'service_role')
            AND has_function_privilege(reachable.oid, f.oid, 'EXECUTE')
    ) THEN
        RAISE EXCEPTION 'Business enqueue fragments must be internal to the finish transaction owner';
    END IF;
END;
$privileges$;
COMMIT;
