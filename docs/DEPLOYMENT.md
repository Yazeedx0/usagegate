# Deployment

**Docker Compose is the main and supported install.** The Helm chart is experimental.

UsageGate is **one application image**, **one PostgreSQL database** and **zero mandatory
external services** (no Redis, Kafka, ClickHouse, object store or Kubernetes requirement).
PostgreSQL stores budgets, the double-entry ledger, jobs, alerts, outbox and sessions.

## Fast paths

| Goal | Command |
|---|---|
| Zero-config demo (< 2 min target) | `uv run usagegate demo` from a checkout (no container image is published yet) |
| One-command single server | `./install.sh --non-interactive --dir /opt/usagegate` |
| Guided setup | `usagegate init` |
| Existing PostgreSQL | `usagegate init --mode external --external-db-url ... --external-owner-dsn ...` |
| Diagnostics | `usagegate doctor [--json] [--strict]` |
| Backup/drill | `usagegate backup --verify --create` / `usagegate restore <manifest.json>` |
| Upgrade | `usagegate upgrade --image <pinned-image>` |
| Demo traffic | `usagegate demo traffic --requests 1000 --budget 10` |

`usagegate init` supports **Local Demo**, **Self-hosted Single Server**, **Existing
PostgreSQL** and **Kubernetes (experimental)** (generates `values.yaml` and prints Helm commands; it does not
touch an unknown cluster). Secrets are CSPRNG-generated and written to a `0600` `.env`; values
are never printed. The AI assistant option is recorded, but model access remains disabled until
`USAGEGATE_PLANNERS` is explicitly wired (it can incur model costs).

## Single image and roles

Build: `docker buildx build --platform linux/amd64,linux/arm64 -t <repo>/usagegate:<tag> .`

`USAGEGATE_ROLE` selects the process inside the single image:

| Role | Process |
|---|---|
| `all-in-one` (default) | API + settlement worker + operations worker |
| `api` / `admission` / `dashboard` | FastAPI admission/management/console + built React SPA |
| `worker` | settlement/poster/audit worker |
| `operations` | alerts, jobs, imports and delivery worker |
| `migrate` | one-shot role bootstrap (when admin DSN provided) + advisory-locked migrations |
| `init` | declarative idempotent headless initialization |

The image runs as UID/GID `10001`, read-only root filesystem with `/tmp` tmpfs, drops all Linux
capabilities, has `/healthz` (liveness) and `/readyz` (readiness: DB reachable + schema revision
exactly at the image migration head), and handles `SIGTERM` with a bounded drain window. API,
worker and migration containers **fail closed** on a missing/pending/unknown schema revision.

## Migrations

Alembic SQL migrations run under a PostgreSQL advisory lock, so concurrent migration jobs are
serialized and idempotent. Production Compose runs the `migrate` service and gates `api`,
`worker` and `operations` on `service_completed_successfully`; the Helm chart uses a
pre-install/pre-upgrade Hook Job. Services never start against an incompatible schema.

## Production Compose

`compose.yaml` is the single-server production stack: `db` (PostgreSQL 17, healthchecked),
one-shot `migrate`, `api` (serves the built console), `worker`, `operations`, optional
`init` (`--profile headless`). It uses `.env.example` as the variable contract; production
validation rejects weak/default DB passwords and short peppers. `compose.demo.yaml` preserves
the synthetic demo stack with its own `usagegate-demo` project/volumes.

### External PostgreSQL

Use `compose.external-db.yaml` with:

- `USAGEGATE_DATABASE_URL` (application role, may point at PgBouncer transaction pooling)
- `USAGEGATE_LISTEN_DATABASE_URL` (direct PostgreSQL connection, required for credential
  invalidation `LISTEN`)
- `USAGEGATE_OWNER_DSN` (migration/schema owner role)
- optional `USAGEGATE_EXTERNAL_ADMIN_DSN` (cluster admin for first-time `bootstrap` role
  creation)
- `USAGEGATE_PGBOUNCER=1` when pooling in transaction mode (disables client prepared
  statements; role-level settings survive pooling)
- SSL in DSNs: `sslmode=require` or `verify-full` with `sslrootcert`

Requirements: PostgreSQL **15–17**, roles `usagegate_owner` and `usagegate_app` (or admin DSN
for first bootstrap), schema `usagegate`, `pgcrypto`/built-in functions already used by
migrations (no external extensions beyond core PostgreSQL). `usagegate doctor` checks
reachability, version, write-primary (S5), replication/durability mode, schema revision and
SSL status.

## Headless initialization

Idempotent declarative init (`USAGEGATE_ROLE=init`, `usagegate-server init`, or Compose
`--profile headless init`). Provide `USAGEGATE_HEADLESS_CONFIG` JSON or
`USAGEGATE_HEADLESS_*` variables: organization UUID/name, admin login/password, project
UUID/name/selector/limit in **integer nano-USD**, optional root limit/window, and optional
service key file path. Rerunning with the same inputs creates nothing, keeps the existing
organization/admin/password, preserves existing budgets and keeps the same API key. Secrets are
written atomically `0600`; plaintext keys/passwords are never logged or returned (only key ID and
file path are reported).

## Backup, PITR, restore and upgrade

See [Backup, restore and upgrades](deployment/BACKUP_RESTORE.md). Summary:

- `usagegate backup [--verify] [--create]` writes a `pg_dump -Fc` archive plus a
  `usagegate-backup/1` manifest (SHA-256, byte size, schema revision, timestamp, ledger/journal
  watermark, spent totals). `--verify` checks the checksum, restores into an ephemeral
  PostgreSQL container, runs `ug_financial_audit` across all orgs and compares watermark values.
- Retention pruning keeps the newest N manifests/dumps.
- `usagegate upgrade` runs pre-flight doctor, creates and verifies a pre-upgrade backup, pulls
  the image, runs the standalone migration job, rolls out containers, waits for `/readyz` and
  runs a ledger audit. Migration failure stops before serving replicas restart. Image rollback
  is safe only for expand/contract migrations; otherwise restore the pre-upgrade backup.
- **Stale restore protection:** a restore always stops serving processes, restores the dump,
  migrates to the current head, pauses admissions for every organization, records a
  `restore_events` row with backup/live watermarks, and runs the post-restore financial audit.
  It refuses to resume if the audit fails. Resuming requires
  `usagegate restore --resume --actor <name> --note <reason>` (recorded in `restore_events` and
  `admin_history`). Rewinding spend/ledger watermarks prints an explicit warning; the pause +
  audit + audit trail prevents silent budget reopening.
- **Un-flushed SDK spool events:** events buffered locally after the backup snapshot are not in
  the restored database. SDK spools use gap-free `local_seq`, durable attempt intents and
  idempotent `event_id`s. After restore, keep the same SDK spool directories and start the
  same server/contract; replay is at-least-once and deduplicated by the inbox. Facts for
  reservations that existed in the snapshot are applied idempotently by the poster. Facts for
  reservations created *after* the snapshot (unknown reservation) are rejected/quarantined by
  the server and must be reconciled against provider billing; do not fabricate charges or
  delete spool evidence. Confirm the restored schema includes the active pricing snapshot and
  keep admissions paused until the post-restore audit and operator resume complete.
- PostgreSQL PITR config starting point: `deploy/postgres/pitr/postgresql.conf`. For strict
  budgets, durability assumptions S1–S7 in `docs/FAILURE_SEMANTICS.md` still apply; use
  synchronous replication with fenced promotion or record operator attestations.

## Deployment architectures

### A. Single server

```mermaid
flowchart LR
    App[Your app + UsageGate SDK] ==>|direct model traffic| Provider[AI provider]
    App -.->|metadata admission/ingest| Proxy[TLS reverse proxy]
    Proxy --> API[API + React console]
    API --> PG[(PostgreSQL 17)]
    Worker[Settlement worker] --> PG
    Ops[Operations worker] --> PG
    Backup[Backup timer] --> PG
    subgraph One host / Docker Compose
      Proxy
      API
      Worker
      Ops
      PG
      Backup
    end
```

Single container per role from one image; PostgreSQL is the only stateful service. No Redis,
Kafka, ClickHouse or Kubernetes.

### B. Existing infrastructure

```mermaid
flowchart LR
    SDK[SDK] -.->|/v1| Ingress[Ingress / Service]
    Ingress --> A1[API replica]
    Ingress --> A2[API replica]
    A1 --> PG[(Existing PostgreSQL)]
    A2 --> PG
    W1[Worker] --> PG
    O1[Operations] --> PG
    M[Migration Job hook] --> PG
    Init[Headless init Job] --> PG
    Prom[Prometheus] --> A1
```

Deploy only the roles needed; use an already-operated PostgreSQL/PgBouncer, your ingress/TLS
and external secrets. Toggle components in Helm values and run migration/headless init as Jobs.

### C. Production high availability

```mermaid
flowchart TB
    SDK[SDK clients] --> LB[Load balancer]
    LB --> API1[API replicas x N / HPA]
    LB --> API2[API replica]
    API1 --> PB[PgBouncer transaction pool]
    API2 --> PB
    PB --> PG[(PostgreSQL primary + sync standby)]
    PG --> PG2[(Sync standby / fenced failover)]
    W[Worker replicas] --> PG
    O[Operations replicas] --> PG
    Cron[Backup CronJob / PITR WAL archive] --> PG
    Prom[Prometheus + ServiceMonitor + alerts] --> API1
    Graf[Grafana dashboard ConfigMap] --> Prom
    Mig[Migration Hook Job] --> PG
```

Checklist for strict budgets: synchronous replication or attested managed zero-loss/single-node,
fenced failover (S1–S7), direct `LISTEN` connection, PgBouncer transaction pooling with
`USAGEGATE_LISTEN_DATABASE_URL` direct and `USAGEGATE_PGBOUNCER=1`, HPA/PDB/anti-affinity,
NetworkPolicy, non-root/read-only security context, PITR + offsite backups, health/alert
monitoring, and the M7 durability attestation runbook (`docs/BACKEND_OPERATIONS.md`).

## Helm chart (experimental)

> [!WARNING]
> The chart has never been installed on a real cluster. It passes lint, rendering and schema checks
> only. Its values can change without notice. Use Docker Compose for anything you depend on.

`charts/usagegate` deploys the application only; PostgreSQL 15-17 must already exist. Workloads:
`api` (admission, ingestion, management API), optional `console` (the web console as its own
Deployment and host, with `console.enabled=true` the API Deployment stops serving it), `worker`,
`operations`, a migration Job (Helm pre-install and pre-upgrade hook) and an optional headless
initialization Job. Also HPA, PodDisruptionBudgets, NetworkPolicy (database CIDRs, DNS, outbound
ports for the operations worker), ServiceMonitor, PrometheusRule, a Grafana dashboard ConfigMap and
an optional backup CronJob.

- There are no default secrets. Use `secrets.existingSecret`, or `secrets.create=true` with every
  value set; the pepper must be 64 hexadecimal characters (`values.schema.json` enforces this).
  The Secret and ServiceAccount are created as pre-install hooks so that the migration Job can
  use them.
- The image tag defaults to the chart `appVersion`; set `image.digest` for production.
- The worker and operations processes expose no HTTP port, so they have no probes (see
  [Observability](deployment/OBSERVABILITY.md#changes-the-server-needs)).
- Alerts and the dashboard use only metrics the server exports today.

Verified with `deploy/verify/validate-deployment-assets.sh helm` (Helm 3.16.4 in a container):
`helm lint --strict` and `helm template` for three value sets (`charts/usagegate/ci/`), each
rendered output checked with kubeconform 0.6.7 `-strict` against Kubernetes 1.30 schemas (core
resources and the Prometheus Operator CRDs), and six negative cases that must be refused (no
secret source, inline secret without values, bad pepper, backup without DSN secret, headless
initialization without password secret, unknown key). **No Kubernetes cluster was used**: install,
hook ordering and rollout behaviour are not verified at runtime.

## Other hosts

Docker Compose is the only install we support. On another platform, run the same image once per role
and keep these rules:

- Run `USAGEGATE_ROLE=migrate` to completion before any other role starts, on every release.
- Set `POSTGRES_PASSWORD`, `USAGEGATE_OWNER_PASSWORD`, `USAGEGATE_APP_PASSWORD` and
  `USAGEGATE_API_KEY_PEPPER` to random values. The pepper is 64 hexadecimal characters, so a
  platform's base64 generator does not fit. Keep a copy: keys issued under one pepper stop working
  with another.
- For setup without the console, run `USAGEGATE_ROLE=init` once with `USAGEGATE_HEADLESS_*`.

There is a guide for a [DigitalOcean Droplet](deployment/DIGITALOCEAN.md).

### Without internet access

The server, the workers and the console make no outside calls, and the console bundles its fonts.
The optional FinOps agent does call a model, so leave `USAGEGATE_PLANNERS` unset. Build or pull the
images on a connected machine, move them with `docker save` and `docker load`, and set
`USAGEGATE_IMAGE` to the loaded tag. Compose does not build when the image exists.

## Images and builds

`deploy/build/build-images.sh` builds the image with buildx for `linux/amd64,linux/arm64`, with OCI
labels (version, revision, creation time) and the tags `X.Y.Z` and `X.Y.Z-<revision>`. A revision
with uncommitted changes is labelled `-dirty`. Without `--push` or `--load` the output is an OCI
archive under `dist/images/`; nothing is pushed unless you pass `--push`. Base images in the
`Dockerfile` are pinned by digest (`deploy/build/update-base-digests.sh` prints the current ones).
The image runs as user 10001. Verified: a two-platform build of this tree produced an index
with both platforms (amd64 emulated; the amd64 image was not started).

## Operating the stack

`usagegate init | up | down | restart | status | logs | doctor | backup | restore | upgrade |
rollback | headless-init | key | demo`. Destructive commands (`down -v`, `restore`, `rollback`,
`init --force`, `install.sh --uninstall`) need `--yes` or the typed project name. The project name,
the CPUs the containers may use (`--cpuset`) and the first organization (`--org-name`,
`--admin-login`, `--admin-password-file`, `--project-limit-usd`, ...) can be given as options for
unattended installs; the administrator password is never written to `.env`. Backups and restore:
[Backup and restore](deployment/BACKUP_RESTORE.md). Monitoring:
[Observability](deployment/OBSERVABILITY.md).

## Resource requirements

See measured values and targets in [Deployment benchmarks](BENCHMARKS_DEPLOYMENT.md).
Unmeasured profiles remain **engineering targets, benchmark pending**.

## Security defaults and release caveats

- CSPRNG secrets (`0600`), production weak-secret rejection, non-root container, read-only FS,
  no-new-privileges, dropped capabilities, opt-in metrics only (`/metrics` 404 by default).
- No external telemetry, CDN, Google Fonts or phone-home in the console/API/demo; fonts are
  bundled in the frontend build.
- The Python packages are on PyPI. No container images or npm packages are published yet.
