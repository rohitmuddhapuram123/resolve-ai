-- Provisional local integration only. Does not replace the scheduler migration.
-- Rollback: discard the dedicated integration database.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF current_database() !~ '^resolveai_evidence_payment_contract_[a-f0-9]+$' THEN
        RAISE EXCEPTION 'Disposable payment contract database required';
    END IF;
END;
$$;

CREATE SCHEMA IF NOT EXISTS private;
REVOKE ALL ON SCHEMA private FROM PUBLIC, anon, authenticated, service_role;

ALTER TABLE public.business_events ADD COLUMN band_event_key text;

CREATE TABLE private.integration_band_routes (
    event_id uuid PRIMARY KEY REFERENCES public.business_events(id),
    deployment_id text NOT NULL,
    authority text NOT NULL CHECK (authority <> ''),
    room_id uuid NOT NULL,
    sender_id uuid NOT NULL,
    recipient_id uuid NOT NULL,
    message_type text NOT NULL,
    source_identity jsonb NOT NULL,
    band_event_key text NOT NULL,
    dispatch_id uuid,
    content text NOT NULL,
    started_at timestamptz,
    receipt_id uuid,
    UNIQUE (deployment_id, authority, room_id, sender_id, recipient_id, message_type, source_identity),
    UNIQUE (deployment_id, authority, room_id, sender_id, recipient_id, message_type, band_event_key),
    UNIQUE (authority, receipt_id),
    CHECK (room_id <> sender_id AND room_id <> recipient_id AND sender_id <> recipient_id),
    CHECK (receipt_id IS NULL OR started_at IS NOT NULL)
);
ALTER TABLE private.integration_band_routes ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON private.integration_band_routes FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION private.integration_monitor_key(p_action uuid,p_promise text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog, pg_temp AS $$
    SELECT 'monitor:' || p_action || ':' || encode(sha256(convert_to(p_promise,'UTF8')),'hex')
$$;
REVOKE ALL ON FUNCTION private.integration_monitor_key(uuid,text) FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION private.enqueue_band_event(
    p_event_id uuid, p_deployment_id text, p_band_authority text, p_room_id uuid,
    p_sender_id uuid, p_recipient_id uuid, p_message_type text, p_source_identity jsonb,
    p_event_key text, p_dispatch_id uuid, p_content text
) RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    body jsonb := p_content::jsonb;
    payload jsonb := body->'payload';
    roles text[];
    source jsonb;
    expected_key text;
    uuid_name text;
    hash bytea;
    expected_dispatch uuid;
    storage_key text;
    found_id uuid;
    existing private.integration_band_routes%ROWTYPE;
    slot timestamptz;
BEGIN
    roles := CASE p_message_type
        WHEN 'INVESTIGATE_CASE' THEN ARRAY['atlas','nexus']
        WHEN 'RESOLUTION_RESULT' THEN ARRAY['nexus','atlas']
        WHEN 'MONITOR_COMMITMENT' THEN ARRAY['nexus','sentinel']
        WHEN 'FOLLOWUP_DUE' THEN ARRAY['dispatcher','sentinel']
        WHEN 'VERIFIED' THEN ARRAY['sentinel','atlas']
        WHEN 'ESCALATED' THEN ARRAY['sentinel','atlas']
    END;
    IF roles IS NULL OR jsonb_typeof(body) IS DISTINCT FROM 'object'
        OR jsonb_typeof(payload) IS DISTINCT FROM 'object'
        OR NULLIF(body->>'case_id','')::uuid IS NULL
        OR NULLIF(body->>'correlation_id','')::uuid IS NULL
        OR (body->>'message_type', body->>'sender', body->>'recipient')
            IS DISTINCT FROM (p_message_type, roles[1], roles[2])
        OR body->>'dispatch_id' IS DISTINCT FROM p_dispatch_id::text
        OR (p_dispatch_id IS NULL AND body ? 'dispatch_id')
        OR (body - ARRAY['message_type','case_id','correlation_id','sender','recipient','payload','dispatch_id']) <> '{}'::jsonb
        OR p_event_id IS NULL OR NULLIF(p_deployment_id,'') IS NULL OR NULLIF(p_band_authority,'') IS NULL
        OR p_room_id IS NULL OR p_sender_id IS NULL OR p_recipient_id IS NULL THEN
        RAISE EXCEPTION 'Invalid enqueue envelope or scope' USING ERRCODE = '23514';
    END IF;

    CASE p_message_type
        WHEN 'INVESTIGATE_CASE' THEN
            source := jsonb_build_object('event_key', p_source_identity->>'event_key');
            uuid_name := source->>'event_key';
        WHEN 'RESOLUTION_RESULT' THEN
            uuid_name := (p_source_identity->>'inbound_message_id')::uuid::text;
            source := jsonb_build_object('inbound_message_id', uuid_name);
        WHEN 'MONITOR_COMMITMENT' THEN
            source := jsonb_build_object('action_id', (payload->>'action_id')::uuid::text,
                                        'promised_action', payload->>'promised_action');
            -- Provisional encoding. The agreed identity is the UUID and exact promise.
            expected_key := private.integration_monitor_key((source->>'action_id')::uuid,source->>'promised_action');
        WHEN 'FOLLOWUP_DUE' THEN
            slot := (payload->>'scheduled_for')::timestamptz;
            IF slot IS NULL OR NOT isfinite(slot) THEN
                RAISE EXCEPTION 'Missing or non-finite scheduled slot' USING ERRCODE = '23514';
            END IF;
            source := jsonb_build_object('commitment_id', (payload->>'commitment_id')::uuid::text,
                                        'scheduled_for', to_char(slot AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'));
            expected_key := 'followup:' || (source->>'commitment_id') || ':' || extract(epoch FROM slot);
        ELSE
            source := jsonb_build_object('commitment_id', (payload->>'commitment_id')::uuid::text);
            expected_key := lower(p_message_type) || ':' || (source->>'commitment_id');
    END CASE;

    IF p_message_type IN ('INVESTIGATE_CASE','RESOLUTION_RESULT') THEN
        IF NULLIF(btrim(uuid_name),'') IS NULL THEN
            RAISE EXCEPTION 'Missing dispatch source' USING ERRCODE = '23514';
        END IF;
        hash := public.digest(uuid_send('0bf0f11c-aea7-4ad6-a3d4-96a2feb0b46f'::uuid)
            || convert_to('[' || to_json(p_message_type)::text || ',' || to_json(uuid_name)::text || ']', 'UTF8'), 'sha1');
        hash := set_byte(set_byte(hash, 6, (get_byte(hash, 6) & 15) | 80), 8, (get_byte(hash, 8) & 63) | 128);
        expected_dispatch := encode(substring(hash FOR 16), 'hex')::uuid;
        expected_key := 'band:' || p_message_type || ':' || expected_dispatch;
    END IF;
    IF source IS DISTINCT FROM p_source_identity OR expected_key IS NULL
        OR expected_key IS DISTINCT FROM p_event_key OR expected_dispatch IS DISTINCT FROM p_dispatch_id THEN
        RAISE EXCEPTION 'Conflicting canonical dispatch identity' USING ERRCODE = 'P7501';
    END IF;

    storage_key := 'integration-band:' || encode(sha256(convert_to(jsonb_build_array(
        p_deployment_id,p_band_authority,p_room_id,p_sender_id,p_recipient_id,p_message_type,source
    )::text,'UTF8')), 'hex');
    INSERT INTO public.business_events(id,event_type,event_key,band_event_key,payload,status)
    VALUES (p_event_id,p_message_type,storage_key,p_event_key,body,'pending')
    ON CONFLICT (event_key) DO NOTHING RETURNING id INTO found_id;
    IF found_id IS NULL THEN
        SELECT r.* INTO existing FROM public.business_events e
        JOIN private.integration_band_routes r ON r.event_id = e.id WHERE e.event_key = storage_key;
        IF NOT FOUND OR (existing.deployment_id,existing.authority,existing.room_id,existing.sender_id,
            existing.recipient_id,existing.message_type,existing.source_identity,existing.band_event_key,
            existing.dispatch_id,existing.content) IS DISTINCT FROM
            (p_deployment_id,p_band_authority,p_room_id,p_sender_id,p_recipient_id,p_message_type,source,
             p_event_key,p_dispatch_id,p_content) THEN
            RAISE EXCEPTION 'Conflicting immutable dispatch replay' USING ERRCODE = 'P7501';
        END IF;
        RETURN existing.event_id;
    END IF;
    INSERT INTO private.integration_band_routes(event_id,deployment_id,authority,room_id,sender_id,recipient_id,
        message_type,source_identity,band_event_key,dispatch_id,content)
    VALUES (found_id,p_deployment_id,p_band_authority,p_room_id,p_sender_id,p_recipient_id,
        p_message_type,source,p_event_key,p_dispatch_id,p_content);
    RETURN found_id;
END;
$$;

-- No receipt writer is supplied here. Only the real fenced send finish may bind a receipt.
CREATE FUNCTION private.integration_sent_band_event(
    p_deployment text, p_authority text, p_room uuid, p_sender uuid, p_recipient uuid,
    p_receipt uuid, p_kind text, p_body jsonb
) RETURNS uuid LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
    SELECT r.event_id FROM private.integration_band_routes r
    JOIN public.business_events e ON e.id = r.event_id
    WHERE (r.deployment_id,r.authority,r.room_id,r.sender_id,r.recipient_id,r.receipt_id,r.message_type)
        = (p_deployment,p_authority,p_room,p_sender,p_recipient,p_receipt,p_kind)
      AND e.status = 'sent' AND r.started_at IS NOT NULL AND e.event_type = p_kind
      AND e.band_event_key = r.band_event_key AND e.payload = p_body AND r.content::jsonb = p_body
    FOR SHARE OF r,e
$$;

REVOKE ALL ON FUNCTION private.enqueue_band_event(uuid,text,text,uuid,uuid,uuid,text,jsonb,text,uuid,text),
    private.integration_sent_band_event(text,text,uuid,uuid,uuid,uuid,text,jsonb)
    FROM PUBLIC, anon, authenticated, service_role;
COMMIT;
