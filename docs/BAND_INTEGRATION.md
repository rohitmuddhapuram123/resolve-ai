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

## Accepted limitations

1. Direct REST posting bypasses SDK turn-authority checks. Stop-during-send behavior remains unverified.
2. Startup readiness is logged. The message callback still lacks an explicit gate that waits for readiness before admitting a turn.
3. Replay protection is bounded and process-local. Restarting a worker clears it.
4. Both local workers read a shared credential file. Deployment requires role-specific credential isolation.

The acceptance applies to the synthetic smoke test. Production readiness is pending. M1B.6 will address findings 1 and 2 with offline tests before separately authorized live verification. Durable idempotency belongs to the later database-backed workflow.

## Planned integration

Add runtime recruitment and Sentinel. Route scheduler events via supported BAND transport. Persist correlation IDs and retry delivery safely. In the BAND removal test, the cross-agent workflow must stop or visibly wait, without falling back to direct calls.
