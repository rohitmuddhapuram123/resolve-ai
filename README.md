# ResolveAI

**Autonomous e-commerce issue resolution with durable follow-ups and verifiable outcomes.**

Built by **Rohit and Sarvani** for **HackwithHyderabad 4.0**.

[Frontend preview](https://resolve-ai-seven-black.vercel.app/) · [API contract](docs/FRONTEND_HANDOFF.md) · [Runtime runbook](database/integration/PAYMENT_RUNTIME.md)

## The problem

Customers may be charged without receiving an order confirmation. ResolveAI demonstrates a durable workflow that investigates this problem, executes a **policy-controlled simulated refund**, and follows up until authoritative evidence permits case closure.

## How it works

1. **Atlas — Investigate:** identifies a captured payment without an order and creates or reuses a case.
2. **Nexus — Act:** checks eligibility and authorization, records an idempotent simulated refund, and creates a commitment.
3. **Sentinel — Follow up:** schedules persistent checks, issues up to three reminders and escalates unresolved cases. An unsettled refund cannot be closed.
4. **Atlas — Verify:** rechecks action-bound settlement evidence, records an audit and closes the case atomically.
5. **Hindsight integration:** queues durable redacted-outcome retention work. Queuing does **not** imply completed retention.

The stack includes **BAND** agent communication, **FastAPI**, **Supabase/PostgreSQL**, and a **React** customer/admin interface.

## Implemented

- Atlas investigation, Nexus simulated recovery, and Sentinel monitoring workflows.
- Fenced BAND outbox, receipt reconciliation, idempotency, replay protection, recovery and commitment scheduling.
- Authoritative settlement evidence, verified closure, audit history, three-reminder escalation and durable memory jobs.
- Supabase Auth bearer-token checks, server-owned customer/admin authorization and scoped API reads.
- Customer and admin frontend with OpenAPI-aligned adapters and authenticated-session integration.

## Local setup

Use Python 3.11 and install dependencies from [backend/requirements.txt](backend/requirements.txt). Configure a Git-ignored root `.env` with the applicable **server-side** variables: `SUPABASE_URL`, `SUPABASE_PROJECT_REF`, `SUPABASE_PUBLISHABLE_KEY`, `SUPABASE_SERVICE_ROLE_KEY`. Never commit credentials.

From the repository root:

```sh
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

- Health: http://127.0.0.1:8000/api/health
- Interactive docs: http://127.0.0.1:8000/docs
- OpenAPI: http://127.0.0.1:8000/openapi.json
- Identity: `GET /api/me`, requiring `Authorization: Bearer <Supabase access token>`.

This starts **only FastAPI**, not the autonomous agent workers. See [FRONTEND_HANDOFF.md](docs/FRONTEND_HANDOFF.md) for authentication and API responses. For local Vite development, set `VITE_API_URL=http://127.0.0.1:8000`, set `RESOLVEAI_ENABLE_LOCAL_FRONTEND=true` for the API process, and use `npm run dev` under `frontend` with Node.js 22 and dependencies installed.

Independent agent processes, dispatcher, scheduler, disposable PostgreSQL and synthetic triggers are documented in the [runtime runbook](database/integration/PAYMENT_RUNTIME.md) and [persistence handoff](database/integration/RECOVERED_HANDOFF.md).

## Verification and limitations

The latest reported full backend regression passed **461 tests**. The team exercised the captured-payment recovery lifecycle on **disposable PostgreSQL 17.12**, including receipt exclusivity, stale-lease fencing, replay, reminders, escalation, simulated refund settlement, atomic verified closure, rollback and memory-job recovery. Frontend API compatibility and browser testing passed. A **genuine BAND agent handshake** was verified separately.

**Limitations:** The complete business lifecycle used **simulated BAND receipts**; live BAND business-message delivery and completed Hindsight retention/recall remain **unverified**. The persistence candidate awaits final shared production approval. There is no approved hosted backend/API deployment or hosted migration verification. The [Vercel frontend preview](https://resolve-ai-seven-black.vercel.app/) is not a fully connected, authenticated production service.

## Team

**Rohit:** backend, agents, persistence and integration. **Sarvani:** frontend, authentication integration, scheduler and persistence collaboration.

See [AGENTS.md](AGENTS.md) for repository coordination. ResolveAI is a hackathon prototype: all commerce actions are **simulated**, not real refunds.
