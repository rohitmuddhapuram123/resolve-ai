# Team task tracker
Update your own items via PR; mark blocked tasks with reason. Hours are elapsed milestones, not continuous work.

| Window | Rohit | Sarvani | Gate |
|---|---|---|---|
| 0–6h | BAND handshake, Hindsight retain/recall, API skeleton | Supabase migration, seed data, React scaffold | Real integration smoke tests |
| 6–18h | Atlas/Nexus, payment and delivery tools, policy | Customer portal, case list, API client | One end-to-end case |
| 18–30h | Sentinel, BAND follow-up, verified closure | Scheduler, notifications, ledger | Browser closed reminder |
| 30–42h | Memory comparison, duplicate and failure tests | Demo controls, timeline, integration tests | Full demo |
| 42–48h | Backend deployment, docs | Frontend deployment, demo recording | Submission-ready |
| 48–72h | Fixes, optional approval | UX, content, rehearsal | Final submission |

## Rohit
- [ ] Verify SDKs and pin versions
- [ ] Three agent workers and BAND transport
- [ ] Hindsight wrapper and memory isolation
- [ ] API, policy, simulated business tools
- [ ] Verification and tests
## Sarvani
- [x] Schema and synthetic seed data
- [ ] Frontend pages and API client — local tests passed. Waiting on authenticated session and response schemas.
- [ ] Persistent scheduler and notification outbox — local tests passed. Migration 002 is pending joint review and is not approved for deployment. Sentinel and dispatcher integration remain pending.
- [ ] UI integration and deployment
## Both
- [ ] Agree API contract before coding
- [ ] Run memory/BAND tests and record evidence
- [ ] README setup, demo video, live rehearsal
- [ ] Confirm event-specific rules and individual content
