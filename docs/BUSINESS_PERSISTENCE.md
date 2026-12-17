# Business persistence, phase 1

The typed evidence record in `backend/business_evidence.py` and the RPC signatures in `database/drafts/business_evidence.sql` define the evidence storage boundary. Only an approved simulator backend may record synthetic evidence. Never expose these RPCs through a customer route or accept evidence from BAND, Hindsight, or an agent's own conclusion.

| Kind | Subject | Required evidence |
| --- | --- | --- |
| `PAYMENT_CAPTURED` | Payment | Customer, current order link if any, observed capture time, exact amount and explicit currency |
| `REFUND_AUTHORIZED` | Payment without order | Captured payment with matching amount and currency, an explicit authorization timestamp at or after capture, and unused refund state |
| `REFUND_SETTLED` | Payment without order | Matching capture and authorization, accepted refund action, matching simulator reference and amount/currency, and independently settled payment state |
| `DELIVERY_CONFIRMED` | Shipment | Customer and order ownership, accepted logistics action and matching simulator reference, and an independently recorded delivery timestamp and status |

The evidence UUID is supplied once by the trusted writer. Exact replay returns that UUID, including after the business state advances. A different payload for the same UUID, or a different UUID for the same capture, authorization or action completion, conflicts. There is no backfill and no timestamp or currency default. Evidence is immutable. The SQL draft is deliberately unnumbered and lives outside the deployment migration directory. Validate it against PostgreSQL 17+ in a disposable local database, applying the base schema, security migration 001 and the evidence draft in that order. The draft has no scheduler dependency. Keep legacy 002 out of this isolated run and validate the approved replacement split separately when its SQL is available. Before deployment the draft can be discarded. Any later rollback requires a forward migration and a retention decision.

## Independent operations

- Evidence writes use one `record_business_evidence(p_evidence jsonb)` transaction. The backend passes a typed record. SQL checks the database clock, locks current subject ownership and status, checks prior evidence and accepted action when required, then appends. A refund settlement requires the independently updated payment to be `settled` with its refund reference matching the simulator reference. Delivery uses the independently updated shipment's `delivered` status and `actual_delivery`. Both completion timestamps must be at or after action acceptance.
- `read_business_subject(p_customer_id uuid, p_payment_id uuid, p_shipment_id uuid)` reads a single snapshot for one customer and one subject. Atlas consumes `BusinessEvidenceRepository.load_evidence(event)`. Nexus uses `load_payment_snapshot(event)` to obtain the same-snapshot `Evidence` and `PaymentTerms` for the primary payment scenario. The full Nexus context must also use authenticated delivery/case data and a trusted follow-up deadline. Evidence authorization is a positive, amount-bound fact and has no implicit default.
- `read_business_completion(p_action_id uuid)` returns an immutable completion fact only while its authoritative payment or delivery state still agrees. A pending refund with a stable reference returns a separate pending snapshot only if it matches the accepted action and current payment. `BusinessEvidenceRepository.load_completion(commitment)` verifies the action, reference, ownership, subject and order in both cases, and checks the acceptance time when mapping completion proof. Sentinel must still recheck current authoritative state within its fenced finish transaction before emitting proof.

## Pending transactions

| Existing service operation | Atomic boundary and dependency |
| --- | --- |
| Atlas `claim_event`, `get_or_create_case`, `finish_event` | `atlas_payment.sql` supplies a business inbox, 60-second claim fences, active payment-case reuse and a locked evidence recheck. The finish updates the case, records an audit decision and calls `private.enqueue_atlas_investigation` in one transaction. The enqueue provider must exist before applying the draft. |
| Nexus admission and verified refund finish | `nexus_payment.sql` durably admits parsed BAND deliveries with `waiting_receipt` and makes identical admission replays harmless. The owner-only refund finish locks that admission and matches the verified outbox row, full sender/recipient scope, case, workflow and dispatch ID. It rechecks capture and explicit authorization, reserves the unique action key, then commits refund acceptance, audit and both outbound events together. A completed replay returns the stored result event. |
| Acceptance and commitment registration | The refund finish writes `agent_actions.status = 'accepted'`, `request_data.subject_id`, exact `request_data.amount` (decimal string), `request_data.currency`, `result_data.reference` and `result_data.accepted_at`. The payment becomes `pending` with that stable simulator reference. Commitment registration must rebind the accepted action, case, subject, reference and schedule. |
| Sentinel verified finish and Atlas closure | Recheck proof, action, commitment and fence in the completion transaction and enqueue `VERIFIED` through the shared outbox. Atlas separately authenticates and binds the receipt, checks verification, and writes closure and any memory reservation atomically. No evidence RPC in this phase changes case status. |

Sarvani's published migration 002 implements `reserve_followup()`, `begin_followup(...)`, and `record_unresolved_followup(...)`. It reserves by commitment and UTC slot with the event UUID as wire correlation. It matches `pending_refund` for refunds, while the Atlas/Nexus flow uses `payment_mismatch`. The scheduler also expects a pending unset refund reference for its unresolved path. The case eligibility mapping, workflow correlation, lease recovery and verified finish transaction require coordination. The migration does not provide the canonical outbox insert or receipt lookup.

## Frozen enqueue boundary

```sql
private.enqueue_band_event(
    p_event_id uuid, p_deployment_id text, p_band_authority text, p_room_id uuid,
    p_sender_id uuid, p_recipient_id uuid, p_message_type text, p_source_identity jsonb,
    p_event_key text, p_dispatch_id uuid, p_content text
) RETURNS uuid
```

The producer supplies the durable event UUID before serialization. The helper validates the exact content and derives its JSONB payload. It returns the persisted `business_events.id`, including the original ID for an identical scoped replay. The replay leaves state, fence, receipt and `started_at` intact. SQLSTATE `P7501` signals conflicting immutable identity or content and must abort the enclosing finish. `p_event_key` is stored in `business_events.band_event_key` and returned as `OutboxClaim.event_key`. `business_events.event_key` is the separately derived, globally unique internal storage key.

| Message | Exact source identity fields | Dispatch ID |
| --- | --- | --- |
| `INVESTIGATE_CASE` | `{"event_key":"<original Atlas source key>"}` | Required |
| `RESOLUTION_RESULT` | `{"inbound_message_id":"<BAND UUID>"}` | Required |
| `MONITOR_COMMITMENT` | `{"action_id":"<UUID>","promised_action":"<exact action>"}` | NULL |
| `FOLLOWUP_DUE` | `{"commitment_id":"<UUID>","scheduled_for":"2026-12-17T12:30:00.000000Z"}` | NULL |
| `VERIFIED` | `{"commitment_id":"<UUID>"}` | NULL |
| `ESCALATED` | `{"commitment_id":"<UUID>"}` | NULL |

UUID strings are lowercase and hyphenated. `FOLLOWUP_DUE` source identity normalizes its timestamp to six fractional digits and a UTC `Z`. Its published key and wire payload stay unchanged. The reservation event correlation remains separate from the workflow correlation.

`database/drafts/business_enqueue.sql` checks the upstream function signature and supplies the exact named arguments for the Atlas handoff, Nexus result and optional monitoring commitment. The business finish owner supplies the durable IDs, trusted identity scope and original source identity. The monitoring canonical key comes from the shared outbox contract. Both Nexus calls run inside the same transaction, with accepted outcomes requiring the paired commitment. The file has no direct application grant, outbox implementation, scheduler logic, or transaction that mutates business state.

The PostgreSQL application order after the base schema and 001 is evidence, Sarvani's matching outbox migration, business enqueue callers, Atlas payment persistence, then Nexus payment persistence. `AtlasPaymentRepository` implements the existing Atlas store and evidence methods for payment mismatch. `NexusPaymentRepository.admit(PlatformMessage)` authenticates the existing wire parser's room, sender and recipient metadata before calling the admission RPC. The private refund finish is not granted to the API service role. Its future owner-only caller must verify receipt ownership and pass the persisted Atlas outbox UUID in the same transaction. The published dispatcher validates the monitoring payload but defines no canonical monitoring key string. Supply the shared key to that caller once the provider publishes it. Until both dependencies are available, no admitted delivery can enter the refund finish through the adapter. PostgreSQL execution is still pending.

Sentinel's `FollowupClaim.reservation_id` comes from the persisted scheduler claim and is matched to the incoming wire correlation. `Commitment.correlation_id` remains the stable workflow UUID emitted on `VERIFIED` and `ESCALATED`. The scheduler adapter must populate both identities and accept a pending refund with a stable reference without interpreting it as settlement.

## Local validation

After creating an approved disposable local PostgreSQL database with a name beginning `resolveai_evidence_`, apply the base schema, migration 001 and the evidence draft. Run `psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -d <disposable_database> -f database/drafts/check_business_evidence.sql`. The script rejects a non-loopback connection or PostgreSQL below 17, checks effective client grants and service-role RPC behavior, and rolls back its synthetic rows. It has no dependency on the outbox draft.

For local database verification, run two independent sessions at Read Committed. Hold an insert open in session A and submit the identical UUID and fact in session B. After A commits, B must return the same UUID and the ledger must contain one row. Repeat with a different UUID for the same logical fact and expect SQLSTATE `23505`. Repeat with A rolling back and verify that B can insert once. Test the same logical-key collision for capture, authorization and settlement. Check restricted access via `SET ROLE anon`, `SET ROLE authenticated` and a fresh role without explicit grants to detect PUBLIC access. Check service-role RPC execution and denial of direct ledger access separately. Inspect RLS and each function's stored search path.

Phase 1 leaves the hosted fixture unchanged. The next integration step is to verify the three evidence RPCs and their privileges on an isolated PostgreSQL database, then wire the primary Atlas/Nexus flow once the fenced enqueue and receipt contracts are available.

## Phase 2C payment lifecycle

Apply the unnumbered `payment_lifecycle.sql` and `payment_outcome_memory.sql` drafts after the payment evidence, enqueue, Atlas, and Nexus drafts. Roll back an isolated validation by discarding the disposable database. Treat a deployed schema change as forward-only and preserve verified closure records.

- `PaymentLifecycleRepository.admit_monitor(PlatformMessage)` and `consume_atlas(PlatformMessage)` authenticate BAND metadata and apply the shared business envelope validator. They call `public.admit_payment_lifecycle_delivery(jsonb,uuid,uuid,uuid,jsonb)` and return a `LifecycleReceipt`. Admission uses the authority and receipt UUID, stores the authenticated scope and parsed envelope, and returns `waiting_receipt` until processed. Exact replays return the existing state. Conflicting content fails with `P7501`.
- `private.apply_payment_lifecycle_delivery(text,uuid,uuid,uuid,text)` runs within the future trusted caller's transaction. Its arguments are authority, inbound receipt UUID, verified outbox UUID, committed evidence UUID for `VERIFIED`, and trusted policy version for closure. The finalized receipt provider must verify ownership and routing scope before calling it. The function also compares the stored outbox envelope and route to the admission. It has no worker grant. Unknown receipt ownership leaves the admission recoverable.
- A monitoring delivery is joined to the completed Nexus admission and accepted action. Registration preserves the accepted deadlines, persists the action and stable workflow binding, and reuses the commitment for the same action and promised check. Nexus acceptance now records the original due and next-check timestamps with the simulator reference. The scheduler owns later schedule changes.
- The accepted Nexus result produces an Atlas audit record while the case remains awaiting verification. Other F02 combinations use the private non-acceptance path below and require its completed receipt and result provenance. A Sentinel escalation needs the persisted escalation and is stale once a matching settlement proof exists.
- Verified closure requires the scheduler's committed completion and evidence binding, and independently checks the current payment, action, case, commitment, workflow, simulator reference, and immutable settlement fact. The owner-only caller must read the committed evidence ID from the real Sentinel result. The draft does not define that lookup or the scheduler finish. Closure uses `atlas:close_verified:<case UUID>` and commits resolution evidence, timestamp, audit and an optional memory job together. Identical closure replays have no second audit or job.
- `PaymentOutcomeMemoryRepository` implements the existing `OutcomeMemoryRepository` methods using `read_closed_payment_outcome(uuid)`, `claim_payment_outcome_retention(uuid,uuid,text,text,uuid)`, and `finish_payment_outcome_retention(uuid,uuid,text)`. The claim rechecks current memory policy and the committed evidence. The job freezes its bank, document, original operation UUID, and three-minute lease. The first lease submits. An interrupted or ambiguous attempt can only poll the original operation. Accepted and completed remain distinct. Memory result writes affect only the fenced job.

These drafts need real PostgreSQL testing for privileges, concurrent registration, closure/audit/job rollback, and retention fencing. Integrate the production caller only after the corrected outbox, authenticated receipt lookup, canonical monitoring key, and scheduler verified-finish contract are available.

## Phase 2D.2 Nexus non-acceptance

Apply `nexus_non_acceptance.sql` after `nexus_payment.sql` and before `payment_lifecycle.sql`. Its owner-only staging function reserves an immutable result against an admitted receipt. Waiting receipt state is preserved. An identical body reuses the reserved UUID and conflicting content fails with `P7501`. An action-bearing rejection or uncertain result requires a non-accepted action already bound to the delivery. Current refund acceptance does not create that action provenance.

The private finish requires a trusted receipt-owned Atlas outbox row identified by the future caller in the same transaction. It delegates to the frozen enqueue helper, records the returned result outbox UUID, appends the Nexus audit entry and finishes the admission atomically. Atlas applies a non-acceptance result only from that completed provenance, with matching scope, case, workflow, dispatch ID and exact parsed body. Application is audit-only. The receipt provider and corrected enqueue are required to publish and consume these results. The canonical monitoring key is still needed for refund acceptance. The scheduler verified finish and its committed evidence binding are still needed for verified closure.

Proposed coordination order for this payment scenario is inbox/event and commitment binding, commitment slot, payment, case, action, then proof/outbox. Keep the payment before the case in shared transactions and take any needed commitment locks before either. The business-owned statements needing review are `apply_payment_lifecycle_delivery`'s accepted-result and terminal branches (currently case/action/payment), and `record_business_evidence`'s accepted case/action and payment queries. Align them and the scheduler verified/unresolved paths with `atlas_payment_is_actionable` followed by Atlas case locking, and the payment/case locks in `finish_nexus_payment_refund`. Confirm the full order with Sarvani and exercise two-session contention before changing these statements.

## Executable BAND intake

Use a separate PowerShell process per identity after the business admission RPCs are installed.

```powershell
.\.venv\Scripts\python.exe -m backend.business_worker --role atlas --admission-only
.\.venv\Scripts\python.exe -m backend.business_worker --role nexus --admission-only
.\.venv\Scripts\python.exe -m backend.business_worker --role sentinel --admission-only
```

Supply `RESOLVEAI_DEPLOYMENT_ID`, `RESOLVEAI_BAND_AUTHORITY`, `BAND_BUSINESS_ROOM_ID`, all three `BAND_{ATLAS,NEXUS,SENTINEL}_AGENT_ID` values, the selected role's `BAND_{ATLAS,NEXUS,SENTINEL}_API_KEY`, and `SUPABASE_URL`, `SUPABASE_PROJECT_REF`, `SUPABASE_SERVICE_ROLE_KEY`. Sentinel also needs `BAND_DISPATCHER_AGENT_ID`. Process environment takes precedence over the ignored root `.env`. Bootstrap checks the role's admission RPC in the authenticated PostgREST OpenAPI document and verifies BAND credential identity and room subscription. Add `--check-config` to validate local settings without network access.

Atlas durably admits result, verification and escalation messages, Nexus admits investigations, and Sentinel admits monitoring requests. A valid follow-up is deferred before work until the scheduler binding is wired. Confirmed admissions complete their BAND turn with SDK `no_reply`. An unconfirmed database request remains a turn failure with bounded SDK retry against the same durable receipt. These listeners make no business message POSTs. Outbound delivery belongs to the independently fenced outbox dispatcher.

The trusted Atlas operator can submit one payment event with `--investigation-file <path>`. The JSON file has `event_key`, `correlation_id`, `customer_id`, and `payment_id`. Set `RESOLVEAI_PAYMENT_GRACE_SECONDS`. Case outcome retention runs separately with `--retain-case <uuid>`; its repository requires a committed closure and memory job. Atlas jobs use `RESOLVEAI_MEMORY_ENABLED=true`, `HINDSIGHT_BUSINESS_BANK_ID`, and `HINDSIGHT_API_KEY` for enabled memory. The optional `HINDSIGHT_API_URL` must be the supported Cloud endpoint. Supply an already authorized business bank. Memory defaults off and these jobs never use the smoke-test bank.

Full mode is gated before network startup. Live refund and closure still require the corrected dispatcher adapter, receipt ownership and recovery caller, canonical monitoring key, scheduler claim and finish bindings, and production action provenance. Atlas investigation also needs a trusted upstream event source for continuous operation. The operator file is a one-shot source.
