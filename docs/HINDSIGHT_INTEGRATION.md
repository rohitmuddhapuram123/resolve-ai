# Hindsight integration
The standalone memory adapter was verified against Hindsight Cloud with `hindsight-client==1.3.2` in the dedicated `resolveai-smoke-test` bank. The live verification covered retain and recall across fresh Python processes. Business-agent memory wiring has offline coverage and awaits production integration.

Use separate operational and resolution banks for the demo and isolated evaluation banks. Retain redacted case IDs, issue context, actions, verified outcomes, policy versions and lessons. Recall before action selection and log references. Current policy and verified business evidence remain authoritative. Use the same model, tools and policy for memory ON and OFF evaluations. Report degraded mode when memory is unavailable. Reflect and business-worker restart testing remain future work. [Hindsight SDK and server repository](https://github.com/hindsightai/hindsight)

## M1C.5 and M1C.6 live verification

On December 17, 2026, the adapter submitted one synthetic payment reconciliation integration-test fixture to `resolveai-smoke-test` using `hindsight-client==1.3.2`. The fixture described a simulated order match and had no real business outcome. The retain returned HTTP 200 and was accepted. The first GET for the same operation, `ba70b993…`, also returned HTTP 200, but the adapter classified its response as `uncertain` with `invalid_response`. A terminal state could not be verified. The client closed with one submission, one status read and zero recall requests in that run.

All 39 focused tests passed. The offline checks observed zero Hindsight requests for both retain and recall with memory OFF and verified that a disallowed bank is rejected locally. Cloud-side key-scope enforcement remains unverified. No business records were read or modified.

## M1C.5B live operation recovery

On December 17, 2026, two read-only operation listings for `resolveai-smoke-test` returned HTTP 200. Each listed one completed retain near the original submission time, with a UUID whose prefix differed from `ba70b993`. The original operation's terminal status remains unverified. A fresh adapter process recalled four facts with the exact original synthetic document ID, `synthetic-58709bab-47b7-4d3d-baae-393a1087e895`, and matching simulated order-confirmation evidence.

The fallback test reserved client operation UUID `a668d46a-ec32-4770-85e4-3296e51a5b6a` and synthetic fixture ID `synthetic-7f1ddddb-60de-47ea-bae8-beea3c122f76` before submission. The fixture describes a simulated delivery confirmation.

The single fallback retain returned HTTP 200 and echoed the reserved UUID. Its first status response returned HTTP 200, both UUID fields matched, and the status was `pending`. The adapter rejected the two operation-type strings. A subsequent bounded status GET confirmed `completed` and identified both `operation_type` and `task_type` as `batch_retain`. The adapter now recognizes that exact type and still requires a matching operation UUID and explicit `completed` status. The fixed adapter verified completion using the same UUID. A fresh Python process then recalled four facts matching the fallback document ID. Two contained delivery-confirmation evidence, including fact `33176aea-1c77-4e11-9e77-62db8fae9207`.

M1C.5B made eight Hindsight requests, all HTTP 200, consisting of two operation listings, one retain, three operation status reads, and two recalls. The original fixture was never resubmitted. The focused memory suite passed 43 tests, the full backend suite passed 130, and `pip check` reported no broken requirements.

## M3B verified outcome retention

The outcome worker reads an already committed Atlas closure and its persisted Sentinel verification. It retains a fixed redacted template for verified synthetic refund settlement or delivery, keyed by `synthetic-<case UUID>`. Both the adapter and case must have memory enabled. Configure a dedicated allowed business-outcome bank and its scoped credential. The worker rejects the smoke-test bank.

The memory store must reserve a unique bank/document key, persist the operation UUID before sending, and fence result updates. Only the fresh reservation can submit. After acceptance or uncertainty, including a crash before recording the response, recovery may poll the original operation UUID. An unconfirmed or unavailable operation does not authorize a second POST. Acceptance and confirmed completion are stored separately. Memory persistence and service failures leave the business closure intact. M3B uses offline doubles. Durable operations and the business bank have yet to be verified live.
