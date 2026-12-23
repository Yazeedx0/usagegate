# Backend operator notes

Run migrations through 0017. To bootstrap the first console administrator from the browser,
set `USAGEGATE_BOOTSTRAP_TOKEN` (at least 32 random characters) on the API service, open `/setup`,
and submit the token, organization UUID/name, login and password. The endpoint
`POST /v1/setup/administrator` requires `X-Bootstrap-Token` and serializes attempts per tenant.
Remove the token from the API environment after the first administrator exists. The equivalent
offline command remains available: set `USAGEGATE_OWNER_DSN` to the owner connection with the
UsageGate search path and run `uv run python -m usagegate_server.db.initial_admin ORG_UUID LOGIN`.
The operator prompt reads the password without echo. Setup creates the organization when a new
name is supplied, records an audit event, and returns 409 if an administrator already exists.

## Development fixture

Start a fresh explicitly named disposable project. Substitute an unused project
name and port if these are taken. The first startup seeds both tenants. A restart
preserves the database. Use the following reset only on the disposable project.

```sh
USAGEGATE_PORT=8599 docker compose -p ug-disposable up -d --build
docker compose -p ug-disposable logs init
docker compose -p ug-disposable run --rm --no-deps --entrypoint cat init /secret/demo
# Destructive reset of this disposable database and generated credentials
docker compose -p ug-disposable down -v
USAGEGATE_PORT=8599 docker compose -p ug-disposable up -d --build
```

The financial scenario is relative to UTC today. Tenant IDs, event IDs and
credentials are fresh on each reset. Both tenants use the same workload.
No upstream imports or notification targets are enabled by default.

## Operations worker

Mount a read-only directory per organization under USAGEGATE_IMPORT_ROOT
(default /run/imports). The demo has no such mount. Protect the directory
as a secret. Use an organization-wide admin credential in the file admin
for background import jobs. A schedule.json file can contain the following.

```json
{
  "pricing": true,
  "billing": [{
    "account": "e5222096-7f92-4785-90ce-4765cc1db6bf",
    "first": "2026-12-01",
    "source": "csv",
    "exclusive": true,
    "complete": true
  }]
}
```

Use only a single exclusive account covering the whole provider for each UTC day.
The scheduler waits for the account delay and advances from the most recent
successful scheduled job. Five unsuccessful attempts stop that stream.
Manual jobs do not advance the scheduled cursor. Investigate failures in
/v1/records/jobs. There is no automatic repair of a terminally failed stream.
Leave the stream disabled if coverage or attribution is uncertain.

For hourly pricing review use prices.json or an operator-owned prices.url pointing
to an HTTPS M2 artifact, optionally with ref-*.json. The worker stages candidates
for explicit review. It does not promote them. Avoid untrusted feed URLs.
For billing use a folder named with the account UUID and provide the appropriate
key file, YYYY-MM-DD.csv, YYYY-MM-DD.json or cloud.json. The cloud-billing extra
is included in the development image. Use workload identity and the following fields.

- AWS uses account matching the external ID, provider bedrock and Cost Explorer
  UnblendedCost. Estimated reports and non-USD amounts are rejected.
- BigQuery uses billing_project, table (project.dataset.table), project matching
  the external ID, and service ID. The provider is google. Query execution may
  incur cost. The operator must verify export completeness and service scope.

Channels resolve to channels/TARGET.json. A webhook requires kind webhook,
url and a secret encoded as hex (at least 32 bytes). Email requires kind email,
relay, sender and recipient. Enabling a new target can deliver historical alerts.
Delivery is at least once. Deduplicate on alert_id. The worker records up to
eight attempts with exponential backoff. A crash after transport acceptance can
cause redelivery. Hourly spending scans compare the last closed UTC day with seven
consecutive positive days. At twice their mean, one alert is created per node/day.

## Analytics microbenchmark

Use a disposable PostgreSQL database where the benchmark role may create temporary
tables. Set USAGEGATE_DATABASE_URL for this command only. The application role
in Compose deliberately cannot create temporary tables.

```sh
uv run python packages/usagegate-server/benchmarks/analytics.py --rows 250000 --nodes 100 --samples 30
```

The temporary table disappears at commit. The JSON result includes EXPLAIN ANALYZE,
buffers, index names, plan memory where PostgreSQL reports it, Python allocation peak
and p95 driver latency. This isolates a rollup query. It excludes ledger ingestion,
authorization, HTTP and browser work. The 50-million-posting requirement is open.

For a new organization append `--create-name 'Organization name'` to the
initial_admin command with a new UUID. Organization and administrator are
created in the same transaction. Existing tenants use the command without that flag.

## Customer budgets and plans

A subscription plan is a versioned template of daily, weekly and monthly limits with an optional
shared parent project/org node. Create it with PUT /v1/manage/plans/{plan}; register customers
individually with PUT /v1/manage/customers/{customer} or in bulk with
POST /v1/manage/customers/bulk (up to 100,000 identities per request). No budget node is created
per customer at import time: the first admission carrying the trusted customer identifier
materializes one node per configured window, and later admissions synchronize plan/limit changes
in place while preserving existing counters, holds and leases. Unknown or missing customer
identities fail closed once any plan exists. Use overrides in the customer command for individual
limits, suspended for suspension/reactivation, and GET /v1/manage/customers/{customer} plus
/usage for detail/history. Include the customer field on SDK clients or guarded calls.

Notification diagnostics are at GET /v1/notifications/diagnostics and delivery history at
GET /v1/notifications/deliveries. Manual redrive is POST /v1/notifications/alerts/{id}/redrive;
terminal failures are automatically re-queued after the cooldown by the operations worker.
E2 client estimates are recorded with POST /v1/manage/reservations/{rid}/estimates and never
become confirmed charges. Recovery of unpriced E1 usage after a reconciliation run coordinates
a corrected aggregate adjustment automatically.

## Retention

Retention is off by default. It moves finished requests out of the hot tables into `request_archive`; identities,
decisions, totals and the ledger stay (ADR-0024). It needs the schema owner's connection, which the services do not
have, so run it as a separate scheduled job with `USAGEGATE_OWNER_DSN` set.

```sh
usagegate-server retention status --org ORG     # policy, dry run and last runs; changes nothing
usagegate-server retention set --org ORG --enabled yes --actor NAME --reason TEXT
usagegate-server retention run                  # every enabled organization; --every 3600 repeats
usagegate-server retention restore --org ORG --reservation ID --reason TEXT
usagegate-server retention export --org ORG --output archive.jsonl.gz
```

- `status` counts what the next run would archive and why older requests stay (`unresolved`, `unpriced`,
  `quarantined`, `open_lease`, `ledger_mismatch`, `recent`). `ledger_mismatch` needs an investigation: run `audit`.
- Batches commit separately and wait at most 2 seconds for a lock. An interrupted run continues next time.
- `--archive-days` permanently deletes archived detail after that age. Export it first. Reports then name the
  requests they can no longer break down, and invoices of such periods can no longer be reconciled.
- PostgreSQL returns the freed space to the table, not to the file system, until `VACUUM FULL` or an equivalent.

## Optional metered investigations

Leave USAGEGATE_PLANNERS unset for offline deployments. When explicitly enabled,
point it to a private JSON array of objects with organization UUID, server_url
(trusted HTTPS UsageGate endpoint), credential, openai_key, model and spool_root
(a writable persistent local path). Use one spool root per API process. The
credential must have admit and ingest scopes, no admin scope, and a subtree
whose active selector is exactly {"service":"usagegate-finops"}. The server
validates this at startup and the SDK obtains admission before inference.
Use a supported chat model and operator-approved limits. The provider sees
user questions and the planning schema. Enabling this feature can incur costs.
