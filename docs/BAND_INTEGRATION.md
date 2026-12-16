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

The M1B.6B.1 review passed all 69 offline tests, including 20 focused lifecycle cases. The direct REST send retains its eight-second timeout and one attempt with `max_retries=0`. Simulated recovery and shutdown were verified offline. A live regression test for this change is pending. [BAND SDK adapter contract](https://docs.band.ai/reference/sdk/agent-and-config)

## Remaining limitations

- Actual early-message redelivery and continuous admission enforcement through transient disconnects remain unverified.
- Direct REST posting still bypasses SDK turn-authority checks. Atomic server-side authority and the outcome of a POST already underway when STOP arrives remain unverified.
- Replay protection is bounded and process-local. Durable idempotency belongs to the later database-backed workflow.
- Both local workers still read a shared credential file. Deployment requires role-specific credential isolation.

This checkpoint covers startup admission for the two-agent synthetic smoke test. The earlier graceful shutdown evidence and final BAND room-level stopped state remain unverified. Production readiness and the three-agent workflow are pending.

## Planned integration

Add runtime recruitment and Sentinel. Route scheduler events via supported BAND transport. Persist correlation IDs and retry delivery safely. In the BAND removal test, the cross-agent workflow must stop or visibly wait, without falling back to direct calls.
