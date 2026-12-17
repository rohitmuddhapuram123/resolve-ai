-- Apply after nexus_payment.sql and before payment_lifecycle.sql.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE private.nexus_payment_deliveries
    ADD COLUMN non_acceptance_event_id uuid UNIQUE,
    ADD COLUMN non_acceptance_content text,
    ADD CONSTRAINT nexus_non_acceptance_pair CHECK (
        (non_acceptance_event_id IS NULL) = (non_acceptance_content IS NULL)
    );

-- A reservation is only a business draft. It authorizes neither dispatch nor a refund.
CREATE FUNCTION private.stage_nexus_payment_non_acceptance(
    p_authority text, p_receipt_id uuid, p_result_event_id uuid, p_content text
) RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    delivery private.nexus_payment_deliveries;
    body jsonb;
    payload jsonb;
    expected_payload jsonb;
    reason text;
    result_status text;
    action_status text;
BEGIN
    SELECT * INTO delivery FROM private.nexus_payment_deliveries
    WHERE band_authority = p_authority AND receipt_id = p_receipt_id FOR UPDATE;
    IF NOT FOUND OR p_result_event_id IS NULL OR p_content IS NULL OR octet_length(p_content) > 1024 THEN
        RAISE EXCEPTION 'Missing Nexus result provenance' USING ERRCODE = '23514';
    END IF;
    IF delivery.non_acceptance_event_id IS NOT NULL THEN
        IF delivery.non_acceptance_content IS DISTINCT FROM p_content THEN
            RAISE EXCEPTION 'Conflicting Nexus result replay' USING ERRCODE = 'P7501';
        END IF;
        RETURN delivery.non_acceptance_event_id;
    END IF;
    IF delivery.finished_at IS NOT NULL THEN
        RAISE EXCEPTION 'Nexus delivery already finished with another result' USING ERRCODE = 'P7501';
    END IF;
    IF NOT (p_content IS JSON OBJECT WITH UNIQUE KEYS) THEN
        RAISE EXCEPTION 'Invalid Nexus result JSON' USING ERRCODE = '23514';
    END IF;
    body := p_content::jsonb;
    payload := body->'payload';
    reason := payload->>'reason';
    CASE
        WHEN reason IN ('no_active_issue','case_not_eligible','simulation_not_authorized','refund_already_started',
                        'invalid_amount_or_currency','refund_denied') THEN result_status := 'denied';
        WHEN reason IN ('missing_evidence','inconsistent_evidence','unconfirmed_refund_state','reconciliation_required',
                        'refund_policy_unspecified','followup_unspecified','stale_evidence') THEN result_status := 'escalated';
        WHEN reason = 'simulated_action_rejected' THEN result_status := 'escalated'; action_status := 'rejected';
        WHEN reason = 'reconcile_before_retry' THEN result_status := 'uncertain'; action_status := 'uncertain';
        ELSE RAISE EXCEPTION 'Not a persistable Nexus non-acceptance' USING ERRCODE = '23514';
    END CASE;
    expected_payload := jsonb_build_object('status', result_status, 'reason', reason);
    IF action_status IS NOT NULL THEN
        IF NOT EXISTS (SELECT FROM public.agent_actions a
            WHERE a.id = delivery.action_id AND a.case_id = delivery.case_id
                AND a.agent_name = 'nexus' AND a.action_type = 'simulated_refund' AND a.status = action_status) THEN
            RAISE EXCEPTION 'Nexus action result is not durably bound' USING ERRCODE = '23514';
        END IF;
        expected_payload := expected_payload || jsonb_build_object(
            'action_type', 'simulated_refund', 'action_id', delivery.action_id);
    ELSIF delivery.action_id IS NOT NULL THEN
        RAISE EXCEPTION 'Nexus policy stop cannot conceal a bound action' USING ERRCODE = '23514';
    END IF;
    IF body IS DISTINCT FROM jsonb_build_object(
        'message_type', 'RESOLUTION_RESULT', 'sender', 'nexus', 'recipient', 'atlas',
        'case_id', delivery.case_id, 'correlation_id', delivery.workflow_id,
        'dispatch_id', delivery.result_dispatch_id, 'payload', expected_payload
    ) THEN
        RAISE EXCEPTION 'Nexus result envelope does not match its provenance' USING ERRCODE = '23514';
    END IF;
    UPDATE private.nexus_payment_deliveries
    SET non_acceptance_event_id = p_result_event_id, non_acceptance_content = p_content
    WHERE band_authority = p_authority AND receipt_id = p_receipt_id;
    RETURN p_result_event_id;
END;
$$;

-- A trusted caller must prove ownership of p_verified_atlas_event in this transaction.
CREATE FUNCTION private.finish_nexus_payment_non_acceptance(
    p_authority text, p_receipt_id uuid, p_verified_atlas_event uuid
) RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    delivery private.nexus_payment_deliveries;
    saved_event_id uuid;
BEGIN
    SELECT * INTO delivery FROM private.nexus_payment_deliveries
    WHERE band_authority = p_authority AND receipt_id = p_receipt_id FOR UPDATE;
    IF NOT FOUND OR delivery.non_acceptance_event_id IS NULL OR p_verified_atlas_event IS NULL THEN
        RAISE EXCEPTION 'Nexus result or trusted receipt is unavailable' USING ERRCODE = '23514';
    END IF;
    IF delivery.finished_at IS NOT NULL THEN
        IF delivery.atlas_outbox_id IS DISTINCT FROM p_verified_atlas_event THEN
            RAISE EXCEPTION 'Conflicting Nexus receipt owner' USING ERRCODE = 'P7501';
        END IF;
        RETURN delivery.result_event_id;
    END IF;
    IF NOT EXISTS (
        SELECT FROM private.atlas_payment_investigations a
        WHERE a.outbox_id = p_verified_atlas_event AND a.outcome = 'actionable'
            AND a.scope = delivery.scope AND a.case_id = delivery.case_id
            AND a.workflow_id = delivery.workflow_id AND a.dispatch_id = delivery.atlas_dispatch_id
    ) THEN
        RAISE EXCEPTION 'Receipt does not own the staged Nexus result' USING ERRCODE = '23514';
    END IF;
    saved_event_id := private.enqueue_nexus_resolution(
        delivery.non_acceptance_event_id, delivery.scope->>'deployment_id', p_authority,
        (delivery.scope->>'room_id')::uuid, (delivery.scope->>'nexus_id')::uuid, (delivery.scope->>'atlas_id')::uuid,
        p_receipt_id, delivery.result_dispatch_id, delivery.non_acceptance_content);
    IF saved_event_id IS NULL THEN
        RAISE EXCEPTION 'Nexus result outbox UUID is unavailable' USING ERRCODE = '23514';
    END IF;
    INSERT INTO public.agent_logs (case_id, agent_name, event_type, decision_summary, band_message_id)
    VALUES (delivery.case_id, 'nexus', 'payment_non_acceptance',
        delivery.non_acceptance_content::jsonb->'payload'->>'reason', p_receipt_id::text);
    UPDATE private.nexus_payment_deliveries SET atlas_outbox_id = p_verified_atlas_event,
        result_event_id = saved_event_id, finished_at = clock_timestamp()
    WHERE band_authority = p_authority AND receipt_id = p_receipt_id;
    RETURN saved_event_id;
END;
$$;

REVOKE ALL ON FUNCTION private.stage_nexus_payment_non_acceptance(text,uuid,uuid,text),
    private.finish_nexus_payment_non_acceptance(text,uuid,uuid) FROM PUBLIC, anon, authenticated, service_role;
DO $privileges$
BEGIN
    IF EXISTS (
        SELECT FROM pg_roles client JOIN pg_roles reachable ON reachable.oid = client.oid
            OR pg_has_role(client.oid, reachable.oid, 'SET')
        WHERE client.rolname IN ('anon','authenticated','service_role') AND (
            has_function_privilege(reachable.oid, 'private.stage_nexus_payment_non_acceptance(text,uuid,uuid,text)', 'EXECUTE')
            OR has_function_privilege(reachable.oid, 'private.finish_nexus_payment_non_acceptance(text,uuid,uuid)', 'EXECUTE')
        )
    ) THEN RAISE EXCEPTION 'Unexpected Nexus non-acceptance privileges'; END IF;
END;
$privileges$;
COMMIT;
