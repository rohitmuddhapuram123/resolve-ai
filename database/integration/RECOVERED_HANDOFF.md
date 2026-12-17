# Recovered persistence handoff

Status: provisional source review and disposable PostgreSQL verification.
The originals stay in the external handoff directory. The runner adapts only
the scheduler fixture's process host and directories in a scratch overlay.
It preserves the original assertions and copies the exact reviewed draft blobs
from ecfd063fdf04f4faa61562c939a6c0f6b4a9f665. The recovered tests still check
the original SHA-256 pins. Those pins do not cover the later payment-first
lock fix in business_evidence.sql.

Run from the worktree with the existing project interpreter:

    python -B database/integration/check_recovered_handoff.py "<handoff-directory>"

## Application order

The recovered suite applies schema, 001_security_hardening, recovered
002_band_outbox, and recovered 003_commitment_claiming for provider tests.
Its hash-gated combined tests apply schema, 001, reviewed business_evidence,
recovered 002, reviewed business_enqueue and the owner-only receipt probe.
The proposed full integration applies schema, 001, business_evidence,
recovered 002, business_enqueue, receipt probe, recovered 003, atlas_payment,
nexus_payment, nexus_non_acceptance, payment_lifecycle and payment_outcome_memory.
This last order needs a coordinated migration and runtime adapter review.

Recovered 003 replaces the published 002_commitment_claiming for a fresh
candidate. It duplicates existing commitment columns and RPCs if stacked.
Recovered 002 replaces the provisional payment_band_contract provider.
Both define the frozen enqueue signature and band_event_key, with distinct
receipt/dispatch storage. Keep the provisional workflow/runtime RPCs out of the
recovered migration order until they are ported to the authoritative provider.

## Shared decisions

- Enqueue uses the agreed eleven arguments and stores the logical BAND key in
  band_event_key. The recovered internal event_key is outbox:<producer UUID>.
  Preserve wire correlation and source identity when adapting dispatch claims.
- The recovered scheduler and claimer hard-code deployment resolveai-demo-v1
  and authority https://api.band.ai. Python uses configured values. Align both
  on one explicit reviewed scope and bind claims to the configured room.
- The recovered MONITOR_COMMITMENT key is band:MONITOR_COMMITMENT:<action UUID>:<promise>.
  The provisional helper now uses that encoding. Existing provisional queued
  rows need an explicit transition decision before any shared deployment.
- The receipt probe distinguishes owned, pending, invalid and conflict. Only
  owned routes may advance a durable admission. Recheck under the owning
  transaction, retain waiting admissions for pending, and fail closed on
  conflict. The probe is not a public worker RPC.
- Recovered bound scheduling locks case, action, payment, commitment. The
  current payment path locks payment before case and may already hold the
  commitment. Agree on the complete order for reserve, recover, settle and
  close and test against independent sessions before combining writers.
- Recovered scheduling needs cases.workflow_correlation_id and
  commitments.action_id. Connect them to the existing Atlas workflow and Nexus
  action provenance atomically at case and commitment registration. Preserve
  the separate FOLLOWUP_DUE reservation UUID and stable case workflow UUID.
- The bound scheduler has expired-claim recovery and unverified/reminder
  finish. It leaves the action-specific verified finish to Sentinel. Adapt
  Sentinel and Atlas to check the recovered fence, routed receipt and proof in
  owner transactions before creating verified closure, audit or a memory job.
- The recovered provider grants service_role private schema usage and helper
  access for invoker RPCs. This differs from the provisional owner-only design.
  Review narrow public entry points, pinned search paths and effective grants
  before enabling the recovered provider for workers.

## Runnable recovered candidate

Use the existing project interpreter and isolated PostgreSQL container:

    python -B database/integration/prepare_recovered_runtime.py "<handoff-directory>" --test

The runner verifies recovered migration bytes against the recorded SHA-256,
builds a fresh resolveai_handoff_* database, applies the shared schema and
business drafts, and loads only recovered outbox and scheduler providers.
It reuses the provisional durable admission and simulator settlement
functions without installing their provisional queue or scheduler. The
fixture uses labeled offline BAND receipts and rolls its transaction back.

The candidate preserves the recovered outbox's four public RPC signatures.
Use backend.payment_dispatch_worker --recovered-outbox with
RESOLVEAI_DEPLOYMENT_ID=resolveai-demo-v1 and
RESOLVEAI_BAND_AUTHORITY=https://api.band.ai. Register the four agents for
the configured BAND_BUSINESS_ROOM_ID as the database owner. The tested
local fixture registers synthetic UUIDs. Existing local worker settings
differ from the fixed recovered scope, so the recovered adapter fails closed
until the operator supplies the reviewed scope. Do not run both outbox
profiles against the same database.

The recovered role worker uses the existing backend.payment_runtime
commands and the candidate payment_worker_step on the recovered database.
Sentinel verifies and recovers only receipts admitted through its inbox.
The scheduler reserves through the recovered bound function. Verified finish
rechecks the reservation, lease and committed action-specific settlement.
Pending or unavailable evidence routes through the recovered atomic
unverified finish. Pending may produce three reminders before escalation.
Neither branch creates verified closure or a memory job.

The temporary lock-order change is confined to the recovered bound payment
candidate and stays pending teammate review. A disposable database can be
discarded after review. No hosted application order is approved.
