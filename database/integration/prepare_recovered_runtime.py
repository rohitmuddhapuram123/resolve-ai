"""Build the recovered runtime in a fresh database inside the existing test container."""

import argparse
import hashlib
from pathlib import Path
import subprocess
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
CONTAINER = "resolveai-pg17-test"
HASHES = {
    "002_band_outbox.sql": "5847c665a7a221ccb0c5f9075ad25fe6553f0a79a2c6864e44be422c7b59acc5",
    "003_commitment_claiming.sql": "2c3daf6447349a2eceb28b99d25d314e3c3b8853ec8706ab8a2f3be0d77eb0e5",
    "proposed_receipt_lookup.sql": "e37552414899b1cdb2eb8d65cab907e53b30e51aa75e62feb1761d4f2ae4f47c",
}


def read_recovered(directory, name):
    raw = (directory / name).read_bytes()
    if hashlib.sha256(raw).hexdigest() != HASHES[name]:
        raise ValueError(f"Unreviewed recovered migration: {name}")
    return raw.decode("utf-8").replace("\r\n", "\n")


def payment_lock_order(migration):
    """Change only the bound payment path: commitment, payment, case, action."""
    marker = "SELECT * INTO k FROM public.cases WHERE id=case_uuid AND issue_type='payment_mismatch'"
    if migration.count(marker) != 1:
        raise ValueError("Recovered payment lock function changed")
    declaration = "    subject jsonb;\nBEGIN"
    if migration.count(declaration) != 1:
        raise ValueError("Recovered payment lock declarations changed")
    migration = migration.replace(declaration, "    subject jsonb;\n    bound_payment uuid;\nBEGIN")
    early_locks = """PERFORM FROM public.commitments WHERE id=job_id AND case_id=case_uuid FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    SELECT payment_id INTO bound_payment FROM public.cases WHERE id=case_uuid;
    PERFORM FROM public.payments WHERE id=bound_payment FOR UPDATE;
    IF NOT FOUND THEN RETURN NULL; END IF;
    """
    migration = migration.replace(marker, early_locks + marker + " AND payment_id=bound_payment")
    # Claim candidate selection must not pre-lock the case before the payment.
    for order in ("c.next_check_at,c.id", "c.lease_until,c.id"):
        before = f"ORDER BY {order} FOR UPDATE OF k SKIP LOCKED"
        if migration.count(before) != 1:
            raise ValueError("Recovered scheduler scan changed")
        migration = migration.replace(before, f"ORDER BY {order} FOR UPDATE OF c SKIP LOCKED")
    # The public no-argument recovery RPC still scans all expired leases.
    # The inbox worker supplies the full admitted tuple to recover just that slot.
    markers = (
        ("recovery AND c.lease_until<=statement_timestamp() AND c.followup_token IS NOT NULL)",
         """recovery AND c.lease_until<=statement_timestamp() AND c.followup_token IS NOT NULL
                AND (job_id IS NULL OR (c.id=job_id AND c.case_id=case_uuid
                    AND c.followup_event_id=reservation AND c.next_check_at=slot)))"""),
        ("AND c.followup_snapshot->'consumed'='true'::jsonb)",
         """AND c.followup_snapshot->'consumed'='true'::jsonb
                AND (job_id IS NULL OR (b.id=reservation AND c.next_check_at=slot
                    AND b.band_room_id=room AND b.band_receipt_id=receipt)))"""),
    )
    for before, after in markers:
        if migration.count(before) != 1:
            raise ValueError("Recovered scheduler recovery predicate changed")
        migration = migration.replace(before, after)
    return migration


def recovered_admission():
    source = business_fragment("payment_runtime_rpc.sql",
                               "CREATE TABLE private.integration_followup_inbox", "-- Invoked")
    marker = "BEGIN\n    INSERT INTO private.integration_followup_inbox"
    if source.count(marker) != 1:
        raise ValueError("Recovered follow-up admission changed")
    guard = """BEGIN
    PERFORM private.recovered_require_scope(p_scope,p_sender);
    IF NOT EXISTS (SELECT FROM public.business_events e
        WHERE e.id=p_reservation AND e.event_type='FOLLOWUP_DUE'
          AND e.deployment_id=p_scope->>'deployment_id' AND e.band_authority=p_scope->>'band_authority'
          AND e.band_room_id=(p_scope->>'room_id')::uuid AND e.band_sender_id=p_sender
          AND e.band_recipient_id=(p_scope->>'sentinel_id')::uuid
          AND e.payload->>'case_id'=p_case::text AND e.payload->>'correlation_id'=p_reservation::text
          AND e.payload->'payload'->>'commitment_id'=p_commitment::text
          AND (e.payload->'payload'->>'scheduled_for')::timestamptz=p_scheduled
          AND (e.dispatch_state<>'sent' OR e.band_receipt_id=p_receipt)) THEN
        RAISE EXCEPTION 'Follow-up route or receipt does not match its reservation' USING ERRCODE='23514';
    END IF;
    INSERT INTO private.integration_followup_inbox"""
    return source.replace(marker, guard)


def business_fragment(path, start, end):
    source = (ROOT / "database/integration" / path).read_text(encoding="utf-8")
    return source[source.index(start):source.index(end)].rstrip()


def apply(database, statement):
    subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", database],
        input=statement.encode("utf-8"), check=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("handoff", type=Path)
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--test", action="store_true")
    checks.add_argument("--test-reminders", action="store_true")
    args = parser.parse_args()
    outbox, scheduler, lookup = (read_recovered(args.handoff, name) for name in HASHES)
    database = "resolveai_handoff_" + uuid4().hex[:8]
    subprocess.run(["docker", "exec", CONTAINER, "createdb", "-U", "postgres", database], check=True)
    print(database, flush=True)
    def sql(path):
        return (ROOT / path).read_text(encoding="utf-8")
    fragments = (
        sql("database/schema.sql"),
        sql("database/migrations/001_security_hardening.sql"),
        sql("database/drafts/business_evidence.sql"),
        outbox,
        sql("database/drafts/business_enqueue.sql"),
        lookup,
        payment_lock_order(scheduler),
        *(sql("database/drafts/" + name + ".sql") for name in (
            "atlas_payment", "nexus_payment", "nexus_non_acceptance", "payment_lifecycle", "payment_outcome_memory")),
        # Reuse admission and settlement only. The provisional queue and
        # scheduler definitions are deliberately excluded from this schema.
        recovered_admission(),
        business_fragment("payment_workflow.sql", "CREATE FUNCTION private.integration_record_simulated_settlement",
                          "REVOKE ALL ON FUNCTION private.integration_record_simulated_settlement"),
        business_fragment("payment_runtime_rpc.sql", "CREATE FUNCTION public.payment_simulate_settlement",
                          "REVOKE ALL ON FUNCTION public.payment_followup_admit"),
        sql("database/integration/recovered_payment_runtime.sql"),
        sql("database/integration/recovered_payment_grants.sql"),
    )
    for statement in fragments:
        apply(database, statement)
    if args.test:
        apply(database, sql("database/integration/check_recovered_payment_runtime.sql"))
    elif args.test_reminders:
        lifecycle = sql("database/integration/check_recovered_payment_runtime.sql")
        setup, _ = lifecycle.split("FROM recovered_fixture_state;", 1)
        apply(database, setup + "FROM recovered_fixture_state;\n" +
              sql("database/integration/check_recovered_reminders.sql"))


if __name__ == "__main__":
    main()
