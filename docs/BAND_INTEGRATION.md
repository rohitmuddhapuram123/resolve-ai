# BAND integration

Read the [BAND Hacker Guide](https://www.band.ai/hacker-guide) and [BAND documentation](https://docs.band.ai) before coding. Register Atlas, Nexus, and Sentinel independently in a shared workspace if permitted. Verify SDK, adapter, authentication, and message lifecycle behavior against the installed version for each new integration.

## Verified synthetic handshake

The Atlas and Nexus smoke-test SDK calls were checked with Python 3.11.0, `band-sdk` 9.3.1, `band-sdk-core` 7.0.1, and `python-dotenv` 1.2.4. Verification covers the two-worker handshake path. Event-specific access and the planned Sentinel and three-agent workflows still require separate verification. [Python SDK reference](https://docs.band.ai/reference/sdk)

On December 16, 2026, Atlas and Nexus ran in independent Python processes and exchanged a genuine BAND request and acknowledgement. Rohit and ChatGPT reviewed the operator-supplied screenshots for M1B.4 and accepted the M1B.5A review as a conditional pass. Codex’s checkpoint checks were offline.

| Time (IST) | Visible room message |
| --- | --- |
| 21:31:22 | Human kickoff addressed to Atlas |
| 21:31:23 | Atlas sent `HANDSHAKE_REQUEST` to Nexus |
| 21:31:25 | Nexus sent `HANDSHAKE_ACK` to Atlas |

The screenshots showed exactly three visible handshake messages over approximately three seconds. The run and correlation identifiers matched throughout (aliases `demo-run` and `demo-correlation`). The request receipt matched Nexus’s inbound transport message ID (`request-message`), and the acknowledgement receipt matched Atlas’s inbound transport message ID (`ack-message`). Atlas logged `handshake_verified` for the original request.

The subsequent review recorded 53 passing offline tests and zero matching local handshake worker processes after testing. Graceful `worker_stopped` events and the final BAND room-level stopped state remain unverified. The reviewed handshake path made no Supabase, Hindsight, or LLM calls.

## M1B.6B startup admission

| State | Callback behavior |
| --- | --- |
| Starting | The worker validates the room, recipient, sender, and message. Eligible callbacks raise BAND SDK `InputNotAccepted` with one shared readiness future before reserving a run, posting, or settling the message. Invalid input is declined without a readiness promise. |
| Ready | After `Agent.start()` returns, the worker checks that the agent is running, the transport is connected, and the integration room is subscribed. It sets the ready state before completing the future and logging readiness. Completing the future requests SDK recovery. Callbacks recheck admission under the lock and before sending. |
| Closed | Startup failure, observed terminal disconnect, integration-room teardown, or shutdown closes admission. The worker cancels any pending acknowledgement timer and leaves an unresolved startup future untouched, since completing or cancelling it could wake recovery during cleanup. Callbacks waiting on the lock cannot reserve a run or verify an acknowledgement after closure. |

The M1B.6B.1 review passed all 69 offline tests, including 20 focused lifecycle cases. At that checkpoint, the worker used a direct REST send with an eight-second timeout and `max_retries=0`. Simulated recovery and shutdown were verified offline. [BAND SDK adapter contract](https://docs.band.ai/reference/sdk/agent-and-config)

## M1B.6C turn authority

The M1B.6C feasibility experiment passed 18 isolated offline tests. The M1B.6C.1 application integration and M1B.6C.2 checkpoint were verified with Python 3.11.0, `band-sdk` 9.3.1, `band-sdk-core` 7.0.1, and `band-client-rest` 0.0.57. The installed `band-sdk` metadata pins `band-client-rest==0.0.57` exactly. This composition depends on the behavior of those versions.

The worker keeps BAND's default preprocessing and replaces only the configured room's prepared tools. The replacement binds to the active SDK turn and keeps the original record of turn actions. Each worker sends through native `send_message()` inside its callback. The REST wrapper copies the message-creation options and forces `max_retries=0`. Other runtime REST operations delegate to the SDK client. The previous direct REST send path was removed. The startup readiness gate and the admission checks under the callback lock still apply. [BAND SDK adapter contract](https://docs.band.ai/reference/sdk/agent-and-config) · [BAND platform tools](https://docs.band.ai/reference/sdk/platform-tools)

The worker owns and closes the HTTPS client used by the handshake message POST. That client has an eight-second timeout, verifies TLS certificates and hostnames, and disables redirects and environment proxies. The SDK's other runtime REST operations use their separate client. Offline transport tests check configuration and HTTP attempts through HTTPX `MockTransport`. TLS negotiation and BAND server behavior require live evidence.

The checkpoint passed **87 offline tests**, including **19 focused SDK contract cases** and **20 focused lifecycle cases**. Each authorized Atlas request or Nexus acknowledgement made one POST. A missing, mismatched, or revoked turn scope made zero. Retryable HTTP responses, a read timeout, a refused redirect, forbidden responses, and cancellation after dispatch produced at most one POST. The tests also confirmed that an invalid or incomplete receipt leaves the handshake unverified without resending.

The worker recognizes a stopped-room refusal through the SDK's typed STOP cancellation cause. A generic forbidden response stays distinct. Cancellation propagates. An ambiguous outcome after dispatch keeps the run reserved and unverified, with no automatic resend. The standalone CLI suppresses SDK diagnostic output and emits sanitized application logs. SDK diagnostics in other hosts can include upstream receipt details, so those hosts need their own logging controls. [BAND agent lifecycle](https://docs.band.ai/advanced/agent-lifecycle)

At the M1B.6C.2 checkpoint, the startup and turn-authority changes had offline evidence only. The December 16 transcript covered the earlier implementation. The December 17 regression below covers the hardened normal handshake.

## M1B.6E hardened live regression

On December 17, 2026, Rohit completed the normal Atlas–Nexus handshake in **ResolveAI — Integration Lab** (`f03e80fa-7946-417c-895e-6780bcc8a1b9`) using the hardened worker at `52f689bef971d4e84639efc8134a2256c5df8fdf`. The live evidence comes from Rohit's account of the terminal and BAND transcript screenshots.

### M1B.6D.1 preflight

The preflight verified Python 3.11.0, `band-sdk` 9.3.1, `band-sdk-core` 7.0.1, and `band-client-rest` 0.0.57. All 87 offline tests passed in 5.03 seconds. The Windows process audit found zero local handshake workers before the live run.

All eight authenticated, read-only BAND GET requests returned HTTP 200. Atlas and Nexus authenticated independently, and each agent's room list contained only the designated integration room. The configured operator was the room owner and owned both agents. The GET responses established identity and membership. The operator checked the initial STOP/PLAY state in the room UI. [BAND Agent API](https://docs.band.ai/api/agent-api)

### Normal handshake

Atlas and Nexus were both stopped in the room initially. The transcript showed the following events on December 17, 2026, in IST (UTC+05:30).

| Time (IST) | Observed event |
| --- | --- |
| 10:18:03 | Atlas resumed |
| 10:18:05 | Nexus resumed |
| 10:20:36 | The human operator sent the kickoff to Atlas |
| 10:20:37 | Atlas sent `HANDSHAKE_REQUEST` to Nexus |
| 10:20:38 | Nexus sent `HANDSHAKE_ACK` to Atlas |

Exactly three new handshake text messages were visible. The displayed timestamps put the kickoff and ACK approximately two seconds apart. This interval is a transcript estimate, with no instrumented latency measurement. No errors or duplicate handshake messages were visible in the supplied evidence.

| Evidence | Value |
| --- | --- |
| Run UUID | `a8b8e1be-92a1-44a5-91e8-85b01f24613f` |
| Correlation UUID | `2832d233-ba03-41c5-a71b-c443c6caf62e` |
| Human kickoff transport message ID | `0e48eeb2-e01b-401b-b28f-3f1b9671cb9c` |
| Request message ID | `2d7547cd-c317-4d3d-a8a3-7ca71bdf7dbb` |
| ACK message ID | `7d1b2a5b-0768-4b65-b413-e29280d22e75` |
| Worker process IDs | Atlas `17860`, Nexus `17480` |

Both worker screenshots showed `identity_verified`, `worker_starting`, and `transport_connected`. Nexus logged `request_received` and `ack_sent`. Atlas logged `request_sent`, `ack_received`, and `handshake_verified`. The room, run, and correlation identifiers matched across the terminal and transcript evidence.

- The request ID matched Atlas `request_sent.receipt_id`, Nexus `request_received.transport_message_id`, the BAND ACK `payload.request_message_id`, and Atlas `handshake_verified.request_message_id`.
- The ACK ID matched Nexus `ack_sent.receipt_id`, Atlas `ack_received.transport_message_id`, and Atlas `handshake_verified.transport_message_id`.

### Cleanup and evidence limits

Rohit's screenshots, reviewed in the project mentoring conversation, showed that a subsequent Windows PowerShell audit completed without visible errors and found zero matching handshake workers. BAND recorded Atlas stopping at 10:23:38 IST and Nexus at 10:23:40 IST on December 17, 2026. Both agents displayed the triangle Play control and an offline indicator, confirming restoration to their original stopped room states. Exactly three handshake text messages for the run remained visible.

The normal hardened handshake, message receipt matching, subsequent process audit, and final room-state restoration passed. Rohit closed the original PowerShell tabs, and the `worker_stopped` logs were not retained. Immediate post-exit process status and the graceful shutdown outcome remain unverified. The observed resumes were preparation for the normal handshake. STOP during an in-flight send, early-message redelivery, and readiness through a transient disconnect remain unverified.

## Remaining limitations

- Vendor support for replacing the room tools' REST dependency is unconfirmed.
- Local SDK authority checks cannot make STOP and server acceptance atomic. A POST already underway when cancellation arrives can have an uncertain outcome.
- Actual early-message redelivery and continuous readiness through transient disconnects remain unverified.
- Replay protection is bounded and process-local. Durable replay protection is pending.
- Both local workers read a shared credential file. Role-specific credential isolation is pending.
- Immediate post-exit process status and graceful worker shutdown remain unverified for the December 17 run. The subsequent zero-worker audit and restoration of both agents to their original stopped room states passed.
- Sentinel and the three-agent workflow are pending. Production readiness and exactly-once delivery remain unestablished.

## Planned integration

Add runtime recruitment and Sentinel. Route scheduler events via supported BAND transport. Persist correlation IDs and retry delivery safely. In the BAND removal test, the cross-agent workflow must stop or visibly wait, without falling back to direct calls.
