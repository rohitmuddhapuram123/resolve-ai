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

The original operator-supplied transcript above is evidence for the earlier implementation. The startup and turn-authority changes have offline evidence only. A controlled live regression remains pending.

## Remaining limitations

- Vendor support for replacing the room tools' REST dependency is unconfirmed.
- Local SDK authority checks cannot make STOP and server acceptance atomic. A POST already underway when cancellation arrives can have an uncertain outcome.
- Actual early-message redelivery and continuous readiness through transient disconnects remain unverified.
- Replay protection is bounded and process-local. Durable replay protection is pending.
- Both local workers read a shared credential file. Role-specific credential isolation is pending.
- Live graceful shutdown evidence and final BAND room state remain unverified.
- Sentinel and the three-agent workflow are pending. Production readiness and exactly-once delivery remain unestablished.

## Planned integration

Add runtime recruitment and Sentinel. Route scheduler events via supported BAND transport. Persist correlation IDs and retry delivery safely. In the BAND removal test, the cross-agent workflow must stop or visibly wait, without falling back to direct calls.
