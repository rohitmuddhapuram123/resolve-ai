# API contract v1
JSON, UUID identifiers, UTC ISO-8601 timestamps, INR amounts as decimal strings. Base /api. Errors: {"error":{"code":"...","message":"..."}}. 401/403 authorization, 404 missing, 409 conflict, 422 validation. Demo/admin routes restricted. Customer access scoped to identity. Never expose raw agent secrets.

| Method | Path | Response / request |
|---|---|---|
| GET | /health | status |
| GET | /health/integrations | actual BAND/Hindsight health |
| GET | /customers/{id}/orders | order array |
| GET | /orders/{id} | order |
| GET | /cases | case array, optional status/customer filters |
| POST | /cases | customer_id, order_id optional, description; returns case |
| GET | /cases/{id} | case |
| GET | /cases/{id}/timeline | redacted audit events |
| GET | /cases/{id}/commitments | commitment array |
| GET | /commitments | scoped commitment array |
| GET | /notifications | scoped notification array |
| GET | /agents/activity | redacted agent logs |
| GET | /dashboard/stats | counts by status, verified resolution metrics |
| GET | /memory/{case_id} | redacted memory references |
| POST | /events | event_key, event_type, payload; accepted event |
| POST | /demo/trigger | scenario, memory_enabled; event ID |
| POST | /demo/reset | reset isolated demo data, stop active jobs first |
| POST | /demo/compare | scenario; evaluation run ID |

Case: id, customer_id, order_id (nullable), payment_id (nullable), issue_type, status, priority, assigned_agent, band_room_id, resolution_summary, created_at, resolved_at. Commitment: id, case_id, promised_action, responsible_party, due_at, next_check_at, status, reminder_count. Timeline: id, agent_name, event_type, decision_summary, created_at, band_message_id. Agree changes through PR before implementation. Use generated FastAPI OpenAPI as runtime contract and keep this document aligned.

## Database read endpoints

The backend uses HTTPX and the [Supabase Data API](https://supabase.com/docs/guides/api). The Supabase SDK dependency was removed because it conflicts with the existing HTTPX pin. The server reads `SUPABASE_URL`, `SUPABASE_PROJECT_REF` and `SUPABASE_SERVICE_ROLE_KEY` from the environment or the ignored root `.env`. The URL must match the independently configured hosted project ref. Keep the key on the server.

Array endpoints implemented in M2B use `limit` (default 20, range 1–100) and `offset` (default 0, range 0–10,000) with deterministic ordering. Customer reads are scoped to the customer UUID mapped by a verified principal. Notification reads also require a verified recipient mapping for customer accounts. Dashboard statistics require an admin. They report counts by case status, their sum, and a count of resolved cases with both resolution evidence and a resolution timestamp. Counts are separate reads and can reflect concurrent changes.

The current server has no trusted identity verifier or account mapping. These data routes return 401 with valid database configuration until a verifier is integrated. Missing or invalid configuration and upstream read failures return 503 in the documented error envelope. The health endpoint stays available. M2B was tested offline with a mock HTTP transport. Hosted credentials and the deployed schema remain unverified by this milestone.
