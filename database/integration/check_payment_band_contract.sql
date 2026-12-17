-- Synthetic assertions only. Run after payment_band_contract and business_enqueue.
BEGIN;
DO $$
DECLARE
    room_id constant uuid := 'f3000000-0000-4000-8000-000000000001';
    atlas_id constant uuid := 'f3000000-0000-4000-8000-000000000002';
    nexus_id constant uuid := 'f3000000-0000-4000-8000-000000000003';
    event_uuid constant uuid := 'f3000000-0000-4000-8000-000000000004';
    dispatch_uuid constant uuid := '9da3abf0-36d6-5005-9689-84ccde300235';
    canonical_key constant text := 'band:INVESTIGATE_CASE:' || dispatch_uuid;
    body jsonb := jsonb_build_object('message_type','INVESTIGATE_CASE','sender','atlas','recipient','nexus',
        'case_id','f3000000-0000-4000-8000-000000000005','correlation_id','f3000000-0000-4000-8000-000000000006',
        'dispatch_id',dispatch_uuid,'payload',jsonb_build_object('issue_type','payment_mismatch','priority','high',
            'evidence_summary','Captured payment has no associated order after the grace period.',
            'proposed_next_action','verify_payment_and_check_reconciliation_eligibility'));
BEGIN
    IF current_database() !~ '^resolveai_evidence_payment_contract_[a-f0-9]+$' THEN
        RAISE EXCEPTION 'Disposable payment contract database required';
    END IF;
    IF private.enqueue_atlas_investigation(event_uuid,'synthetic','local',room_id,atlas_id,nexus_id,
        'synthetic-payment',dispatch_uuid,body::text) IS DISTINCT FROM event_uuid THEN
        RAISE EXCEPTION 'First enqueue did not return its event UUID';
    END IF;
    IF private.enqueue_atlas_investigation(gen_random_uuid(),'synthetic','local',room_id,atlas_id,nexus_id,
        'synthetic-payment',dispatch_uuid,body::text) IS DISTINCT FROM event_uuid THEN
        RAISE EXCEPTION 'Exact replay did not retain original event UUID';
    END IF;
    BEGIN
        PERFORM private.enqueue_atlas_investigation(gen_random_uuid(),'synthetic','local',room_id,atlas_id,nexus_id,
            'synthetic-payment',dispatch_uuid,
            jsonb_set(body,'{correlation_id}',to_jsonb('f3000000-0000-4000-8000-000000000007'::uuid))::text);
        RAISE EXCEPTION 'Conflicting replay unexpectedly succeeded';
    EXCEPTION WHEN SQLSTATE 'P7501' THEN NULL;
    END;
    IF private.integration_sent_band_event('synthetic','local',room_id,atlas_id,nexus_id,event_uuid,
        'INVESTIGATE_CASE',body) IS NOT NULL THEN
        RAISE EXCEPTION 'Unsent event returned as an authoritative receipt owner';
    END IF;
    IF NOT EXISTS (SELECT FROM public.business_events e WHERE e.id = event_uuid AND e.band_event_key = canonical_key
        AND e.event_key <> canonical_key AND e.status = 'pending') THEN
        RAISE EXCEPTION 'Canonical event storage assertion failed';
    END IF;
END;
$$;
ROLLBACK;
