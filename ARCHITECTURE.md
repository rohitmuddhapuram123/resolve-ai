# Architecture
```mermaid
flowchart TD
 UI[React customer and admin UI] --> API[FastAPI]
 API --> DB[(Supabase PostgreSQL)]
 API --> E[Event dispatcher]
 S[Persistent scheduler] --> E
 E --> B[BAND communication]
 B <--> A[Atlas case owner]
 B <--> N[Nexus resolution]
 B <--> V[Sentinel verification]
 A --> H[Hindsight]
 N --> H
 V --> H
 A --> DB
 N --> T[Policy checked simulated tools]
 T --> DB
 V --> DB
 V --> M[Notification service]
```
Separate processes for API, Atlas, Nexus, Sentinel and a single scheduler. Shared database stores durable event and commitment records. Dispatcher delivers events to Atlas or Sentinel through verified BAND interfaces. Use stable correlation IDs, deduplication, retry/backoff and recoverable job leases. Never bypass BAND to invoke another agent. API and workers share service modules but not agent reasoning calls. UI polls API every 3–5 seconds initially. Hindsight is advisory; database is authoritative. Deploy workers on always-running host; frontend on Vercel. Single merchant demo, synthetic data only.
