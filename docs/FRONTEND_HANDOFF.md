# ResolveAI frontend handoff

## Supabase session contract

Supabase Auth is the identity provider. Sign in using the project's supported
Supabase Auth client flow, with the project URL and publishable key. Pass the
current user access token in `Authorization: Bearer <access_token>` for each
protected API request. FastAPI has no login, refresh token, logout, or cookie
session endpoint. Supabase issues and refreshes the session. On sign-out, call
Supabase sign-out and immediately clear client session state and polling.
A previously issued access token may remain usable until expiry under the
provider's rules. The API does not maintain a separate token denylist.

The API checks the expected issuer
`https://<project-ref>.supabase.co/auth/v1`, authenticated audience and role,
a nonzero user UUID and expiry. It sends the original bearer to the pinned
project's Auth user endpoint to verify authenticity, then checks that the
returned user matches the token subject. Authorization uses only the verified
user response's administrator-owned `app_metadata.resolveai` object.

After hosted account provisioning is approved, an Auth administrator can
create a synthetic user, confirm or invite through the approved Auth flow,
and assign metadata. For a customer, set
`{"resolveai":{"role":"customer","customer_id":"<existing synthetic customer UUID>"}}`.
For an admin, set `{"resolveai":{"role":"admin"}}`. Use separate accounts.
The notification recipient for a customer is their customer UUID string.
Keep tokens in the session provider and avoid persisting app copies of tokens.
Caller-supplied roles, UUIDs and user metadata do not grant permissions.

## Identity

`GET /api/me` takes the bearer header and returns uncached JSON:

- Customer 200: `{"role":"customer","customer_id":"20000000-0000-4000-8000-000000000002"}`
- Admin 200: `{"role":"admin","customer_id":null}`
- Missing, invalid or expired token 401 with `WWW-Authenticate: Bearer`:
  `{"error":{"code":"unauthenticated","message":"Verified authentication is required."}}`
- Verified account with no valid ResolveAI mapping 403:
  `{"error":{"code":"forbidden","message":"Access is forbidden."}}`

An unavailable integration or missing server configuration returns 503. Use
the identity response to populate the frontend Session role/customerId and
have its request callback attach the current bearer on each request.

## API and access

The [actual generated OpenAPI export](resolveai-openapi.json) is authoritative
for **all exact parameters, JSON fields, nullable types and error envelopes**.
All implemented operations use GET. List responses are bare arrays and use
limit/offset where defined in the schema. The default is limit 20 and offset 0.

| Route | Access and response |
| --- | --- |
| /api/health | Public process liveness, object |
| /api/me | Verified account, role and nullable customer_id |
| /api/cases | Customer's own or admin across customers, case array; optional status and customer_id filters |
| /api/cases/{id} | Customer-owned or admin, case object |
| /api/cases/{id}/timeline | Customer-owned or admin, timeline array; current frontend only exposes this to admin |
| /api/commitments | Customer-owned or admin, commitment array |
| /api/notifications | Customer-owned and matched notification recipient, or admin; notification array |
| /api/dashboard/stats | Admin only, total_cases, cases_by_status and verified_resolutions |
| /api/customers/{id}/orders | Matching customer or admin, order array |
| /api/orders/{id} | Customer-owned or admin, order object |

Cross-customer list filters are forbidden for customer sessions. Detail
queries are ownership-scoped and can return 404 for a different customer's
record. Consumer code should use the exact nullable types in OpenAPI.
The frontend currently calls /api/cases/{id}/commitments, which is absent.
Use /api/commitments and filter returned case_id for the selected case.
Agent activity and memory endpoints are unsupported. Notification, order and
dashboard view-model adapters in the frontend are optional and must be wired.

## Local startup

Run from the integration worktree using the existing Python 3.11 environment.
These dependency installation commands are for a fresh environment and
require permission. They were not run for this handoff.

Windows CMD:

```bat
cd /d "%USERPROFILE%\.codex\worktrees\payment-e2e\resolve-ai"
py -3.11 -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install -r backend\requirements.txt
set RESOLVEAI_ENABLE_LOCAL_FRONTEND=true
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

With Rohit's existing environment, use
`"%USERPROFILE%\OneDrive\Desktop\resolve-ai\.venv\Scripts\python.exe" -m uvicorn backend.main:app --host 127.0.0.1 --port 8000`
from the same directory and skip venv creation and installation.

macOS Terminal, from a local checkout of the identical integration sources:

```sh
cd /path/to/resolve-ai-integration-worktree
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements.txt
export RESOLVEAI_ENABLE_LOCAL_FRONTEND=true
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

macOS installation and startup were not executed on this Windows host.
Local base: http://127.0.0.1:8000. Health: /api/health. Swagger: /docs.
OpenAPI: /openapi.json. These commands start the API only. The payment
processes have separate commands in
[the runtime runbook](../database/integration/PAYMENT_RUNTIME.md).

## Settings and CORS

| Scope | Exact names |
| --- | --- |
| API database, server only | SUPABASE_URL=https://&lt;project-ref&gt;.supabase.co, SUPABASE_PROJECT_REF=&lt;project-ref&gt;, SUPABASE_SERVICE_ROLE_KEY=&lt;server secret&gt; |
| Auth verification, server | SUPABASE_URL, SUPABASE_PROJECT_REF, SUPABASE_PUBLISHABLE_KEY=&lt;project publishable key&gt; |
| Optional API loopback frontend | RESOLVEAI_ENABLE_LOCAL_FRONTEND=true |
| Public frontend | VITE_API_URL=http://127.0.0.1:8000 for local use. An approved public HTTPS API URL is required for Vercel. The frontend's Supabase sign-in integration must receive only the project URL and publishable key. The current frontend code consumes VITE_API_URL and has no Supabase sign-in variables wired. |
| BAND workers and dispatcher | BAND_BUSINESS_ROOM_ID; BAND_ATLAS_AGENT_ID and BAND_ATLAS_API_KEY; BAND_NEXUS_AGENT_ID and BAND_NEXUS_API_KEY; BAND_SENTINEL_AGENT_ID and BAND_SENTINEL_API_KEY; BAND_DISPATCHER_AGENT_ID and BAND_DISPATCHER_API_KEY |
| Scheduler/outbox scope | RESOLVEAI_DEPLOYMENT_ID, RESOLVEAI_BAND_AUTHORITY. Recovered mode validates the handoff deployment and authority and the registered room. |
| Atlas investigation | RESOLVEAI_PAYMENT_GRACE_SECONDS |
| Optional worker-only local PostgREST | RESOLVEAI_LOCAL_POSTGREST_URL=http://127.0.0.1:3000 and RESOLVEAI_LOCAL_POSTGREST_JWT=&lt;disposable JWT&gt; |
| Optional Hindsight | RESOLVEAI_MEMORY_ENABLED=false by default. When enabled, HINDSIGHT_BUSINESS_BANK_ID and HINDSIGHT_API_KEY; optionally HINDSIGHT_API_URL, pinned to the supported endpoint. |

The default CORS origin is https://resolve-ai-seven-black.vercel.app.
The explicit process setting RESOLVEAI_ENABLE_LOCAL_FRONTEND=true also admits
http://localhost:5173 and http://127.0.0.1:5173. CORS permits GET and the
Authorization and Accept headers. Cookie credentials are disabled.
