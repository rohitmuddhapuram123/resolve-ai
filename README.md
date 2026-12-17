# ResolveAI

ResolveAI investigates e-commerce incidents, delegates through BAND and tracks policy-approved simulated actions through verified closure. Built by Rohit and Sarvani for HackwithHyderabad 4.0.

## Implemented

- FastAPI health and identity endpoints, verified Supabase Auth sessions, server-owned customer and admin authorization, and scoped reads for cases, timelines, orders, commitments, notifications and dashboard data.
- Atlas investigation, Nexus simulated refund, and Sentinel follow-up for a captured payment without an associated order. The integration candidate includes a fenced BAND outbox, receipt reconciliation, persistent scheduling, reminders and escalation.
- Action-bound settlement evidence, atomic Atlas closure and audit, and a durable job for retaining a redacted outcome in Hindsight. A queued memory job represents pending work.
- Sarvani’s customer and admin frontend is included at the previously integrated checkpoint. The [Vercel frontend](https://resolve-ai-seven-black.vercel.app) requires a separately approved HTTPS API URL and compatible sign-in wiring for authenticated use.

## Run locally

From the repository root with Python 3.11 and the pinned dependencies in [backend/requirements.txt](backend/requirements.txt) already available, configure an ignored root `.env` with `SUPABASE_URL`, `SUPABASE_PROJECT_REF`, `SUPABASE_PUBLISHABLE_KEY` and the server-only `SUPABASE_SERVICE_ROLE_KEY`.

```sh
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

API health is at [http://127.0.0.1:8000/api/health](http://127.0.0.1:8000/api/health). Swagger and OpenAPI are at `/docs` and `/openapi.json`. For local frontend development, set `VITE_API_URL=http://127.0.0.1:8000` in the frontend and set `RESOLVEAI_ENABLE_LOCAL_FRONTEND=true` in the API process. Use the frontend’s Node.js 22 environment and run `npm run dev` from `frontend` with its dependencies already installed. See the [frontend handoff](docs/FRONTEND_HANDOFF.md) for the session contract.

The API command starts only FastAPI. The [payment runtime runbook](database/integration/PAYMENT_RUNTIME.md) and [recovered persistence handoff](database/integration/RECOVERED_HANDOFF.md) cover disposable PostgreSQL, the separately shared checksum-pinned recovery inputs, process commands and synthetic triggers.

## Verification and limits

The last full backend run reported **461 passing tests**. The captured-payment lifecycle, receipt exclusivity, lease fencing, three-reminder limit, verified closure, atomic rollback and memory-job recovery were exercised on disposable PostgreSQL 17.12. BAND receipts were simulated in that lifecycle. Live BAND delivery and completed Hindsight retention for that workflow remain unverified.

The recovered persistence changes remain provisional pending shared review. This branch has no hosted API deployment or hosted migration verification. Follow [AGENTS.md](AGENTS.md) for repository ownership and coordination.
