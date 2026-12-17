# Provisional payment runtime

The integration SQL is limited to databases beginning with
`resolveai_evidence_payment_contract_` followed by a hexadecimal suffix.
It grants only the named public RPCs to the trusted server-side service role.
Browser roles have no access to these operations.

## Offline verification

From the integration worktree, run these PowerShell commands using the
existing project virtual environment and the isolated PostgreSQL Docker container.
The container needs its existing `anon`, `authenticated`, and `service_role` roles.

```powershell
$py = 'C:/Users/Rohit/OneDrive/Desktop/resolve-ai/.venv/Scripts/python.exe'
$db = 'resolveai_evidence_payment_contract_' + [guid]::NewGuid().ToString('N').Substring(0, 8)
docker exec resolveai-pg17-test createdb -U postgres $db
if ($LASTEXITCODE) { throw 'Disposable database setup failed' }
$files = @(
  'database/schema.sql'
  'database/migrations/001_security_hardening.sql'
  'database/migrations/002_commitment_claiming.sql'
  'database/drafts/business_evidence.sql'
  'database/integration/payment_band_contract.sql'
  'database/drafts/business_enqueue.sql'
  'database/drafts/atlas_payment.sql'
  'database/drafts/nexus_payment.sql'
  'database/drafts/nexus_non_acceptance.sql'
  'database/drafts/payment_lifecycle.sql'
  'database/drafts/payment_outcome_memory.sql'
  'database/integration/payment_workflow.sql'
  'database/integration/payment_runtime_rpc.sql'
  'database/integration/check_payment_workflow.sql'
)
foreach ($file in $files) {
  Get-Content -Raw $file | docker exec -i resolveai-pg17-test psql -X -U postgres -d $db -v ON_ERROR_STOP=1
  if ($LASTEXITCODE) { throw "SQL failed: $file" }
}
$env:RESOLVEAI_RUNTIME_TEST_DB = $db
$env:RESOLVEAI_SCHEDULER_TEST_DOCKER = '1'
& $py -B -m pytest --disable-plugin-autoload -p no:cacheprovider backend/tests/test_payment_dispatch_runtime.py
```

The lifecycle SQL uses labeled offline provider receipts and rolls its fixture
back. The dispatcher test exercises the BAND SDK with HTTP transport doubles
and writes its test receipt through PostgreSQL using the same three RPCs as
the worker. Its synthetic dispatch row stays in the disposable database.

## Independent local worker processes

PostgREST is a separate prerequisite. Use an approved pinned image, a dedicated
Docker bridge, and a fresh PostgreSQL cluster containing only the disposable
payment database. Apply the same file list above to that database. Configure a
dedicated PostgreSQL authenticator LOGIN with NOINHERIT and only permission to
SET ROLE to the disposable cluster's service_role. Grant no private schema
access. Keep PostgreSQL off host ports.

Once the approved image is available locally, supply PGRST_DB_URI (authenticator
DSN for the disposable database) and PGRST_JWT_SECRET (a fresh secret, at least 32
characters) in a local secret environment file. Leave PGRST_DB_ANON_ROLE unset.
Mint a short-lived JWT signed with that secret with role service_role, audience
resolveai-disposable and an expiration. Keep all three values out of Git.

```powershell
# $postgrestImage is the approved pinned local image reference.
# $demoNetwork is the private network shared with disposable PostgreSQL.
# $postgrestEnv is the path to the ignored PostgREST secret file.
docker run --pull never --rm --name resolveai-payment-rest --network $demoNetwork `
  --publish 127.0.0.1:3000:3000 --env-file $postgrestEnv `
  -e PGRST_DB_SCHEMAS=public -e PGRST_JWT_AUD=resolveai-disposable `
  -e PGRST_SERVER_HOST=0.0.0.0 $postgrestImage
```

Before starting workers, confirm the root endpoint rejects an unauthenticated
request and accepts the disposable JWT. Bind PostgREST to the host loopback
only. The worker's explicit local configuration is
RESOLVEAI_LOCAL_POSTGREST_URL=http://127.0.0.1:3000 and
RESOLVEAI_LOCAL_POSTGREST_JWT. Use a fresh ignored worker environment file.
This mode sends a Bearer header, rejects project-bound Supabase tokens and
never falls back to cloud credentials when either local setting is present.
The normal Supabase client keeps its exact HTTPS project URL restriction.

Set RESOLVEAI_DEPLOYMENT_ID, RESOLVEAI_BAND_AUTHORITY, BAND_BUSINESS_ROOM_ID,
all four BAND_&lt;ROLE&gt;_AGENT_ID and BAND_&lt;ROLE&gt;_API_KEY pairs,
RESOLVEAI_PAYMENT_GRACE_SECONDS, and RESOLVEAI_MEMORY_ENABLED=false.
The dispatcher needs its own BAND identity. Check the configuration first.

```powershell
& $py -B -m backend.payment_dispatch_worker --env-file $envFile --check-config
foreach ($role in 'atlas','nexus','sentinel','scheduler') {
  & $py -B -m backend.payment_runtime --env-file $envFile --role $role --check-config
  if ($LASTEXITCODE) { throw "Configuration failed: $role" }
}
```

The remaining commands require explicit authorization for BAND business messages.
Run each listener in its own terminal.

```powershell
& $py -B -m backend.payment_runtime --env-file $envFile --role atlas --listen
& $py -B -m backend.payment_runtime --env-file $envFile --role nexus --listen
& $py -B -m backend.payment_runtime --env-file $envFile --role sentinel --listen
```

Run the following loop in a separate terminal for the dispatcher and processing
steps. Stop on RPC failure so an operator can inspect the durable state.

```powershell
while ($true) {
  & $py -B -m backend.payment_dispatch_worker --env-file $envFile
  if ($LASTEXITCODE) { break }
  foreach ($role in 'atlas','nexus','sentinel','scheduler') {
    & $py -B -m backend.payment_runtime --env-file $envFile --role $role
    if ($LASTEXITCODE) { throw "Payment step failed: $role" }
  }
  Start-Sleep -Seconds 2
}
```

Seed one explicitly synthetic captured payment without an order and record
matching capture and refund-authorization evidence through the existing
evidence RPC. Create the trigger JSON with its customer_id, payment_id, a
stable event_key and a workflow UUID in correlation_id.

```powershell
& $py -B -m backend.payment_runtime --env-file $envFile --role atlas --investigation-file $triggerFile
& $py -B -m backend.payment_runtime --env-file $envFile --role scheduler --settle $actionUuid $evidenceUuid $observedAt
& $py -B -m backend.payment_runtime --env-file $envFile --role atlas --retain-case $caseUuid
```

Supply the accepted action UUID and a timezone-qualified observation timestamp
for settlement. Reuse the evidence UUID and timestamp for recovery. The Atlas
step prints the closed case UUID. The retention command is safe with memory
disabled. An enabled run requires separate authorization and the operational
Hindsight bank configuration.

For shutdown, interrupt the dispatcher loop first, then the three listeners.
Stop the dedicated gateway with docker stop resolveai-payment-rest. Preserve
the database until the operator has reviewed the results. A restarted
dispatcher reconciles attempted deliveries through history.

## Recovered autonomous application

Use the recovered schema from prepare_recovered_runtime.py and the local
PostgREST setup above. Do not layer the recovered and provisional outboxes in
the same database. The recovered deployment and authority are
resolveai-demo-v1 and https://api.band.ai. Use those exact settings in the
ignored candidate environment, with the independently verified business
room and its four registered agent UUIDs. Existing values for the earlier
provisional scope will fail the recovered checks. Leave the other
environment files unchanged. A successful process boot verifies the database
registration before opening a BAND listener.

The smallest topology is one machine with PostgreSQL and PostgREST, the
FastAPI process, three independently authenticated agent listeners/processors,
one dispatcher, one scheduler, and an optional memory process. The browser
points at FastAPI. Never expose PostgREST or database credentials to it.

Start PostgreSQL and the authorized gateway first, then the API and the
three listeners. Start the dispatcher and scheduler last. The following
worker commands are for approved live-provider operation. In offline testing,
use prepare_recovered_runtime.py --test or --test-reminders. They use
explicitly labeled fixture receipts and never contact a provider.

    python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
    python -m backend.payment_runtime --env-file <ignored-env> --recovered --role atlas --listen --poll-seconds 2
    python -m backend.payment_runtime --env-file <ignored-env> --recovered --role nexus --listen --poll-seconds 2
    python -m backend.payment_runtime --env-file <ignored-env> --recovered --role sentinel --listen --poll-seconds 2
    python -m backend.payment_dispatch_worker --env-file <ignored-env> --recovered-outbox --poll-seconds 2
    python -m backend.payment_runtime --env-file <ignored-env> --recovered --role scheduler --poll-seconds 2
    python -m backend.payment_runtime --env-file <ignored-env> --recovered --role atlas --memory-loop --poll-seconds 2

Use the environment list in docs/FRONTEND_HANDOFF.md. The Atlas trigger uses
the same recovered flag with --investigation-file and the synthetic customer,
payment, event key and workflow UUID. For an approved simulated settlement,
use the scheduler role with --settle ACTION_UUID EVIDENCE_UUID OBSERVED_AT.
The memory process exits immediately when memory is off. With memory
enabled it only leases verified closure jobs and reuses an existing
retention operation after restart.

GET /api/health is process liveness. Check GET /api/me with an authorized
synthetic session for Auth readiness, then a scoped business read for database
readiness. The worker registration RPC verifies scope. Startup failures
exit nonzero and leave queued work durable. Use Ctrl+C (SIGINT from a
supervisor) to stop the processes. Stop the scheduler, then the dispatcher,
then the listeners, memory process and API before stopping the gateway.
On restart, a started delivery returns to reconciliation only.

Never set the publishable key or personal bearer as the worker's database
credential. Do not activate hosted SQL, create hosted accounts or start
live sender/memory processes until specifically authorized.
