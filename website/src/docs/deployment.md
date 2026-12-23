---
title: Deployment
summary: One image, one PostgreSQL database, and the commands to run, back up and upgrade them.
---

UsageGate is one application image and one PostgreSQL database. Nothing else is required: no Redis, Kafka, object store or Kubernetes. Docker Compose is the main way to install it.

## Fast paths

| Goal | Command |
|---|---|
| Try it with synthetic data, nothing to configure | `uv run usagegate demo` |
| Send demo traffic against it | `uv run usagegate demo traffic --requests 1000 --budget 10` |
| Guided setup | `usagegate init` |
| Check a running stack | `usagegate doctor` |
| Back up and verify | `usagegate backup --verify --create` |
| Upgrade | `usagegate upgrade --image <pinned-image>` |

The CLI also has `up`, `down`, `restart`, `status`, `logs`, `restore`, `rollback`, `headless-init` and `key`. Commands that destroy data ask you to confirm. The package is not on PyPI yet, so run the CLI from a clone with `uv run`.

## One image, several roles

`USAGEGATE_ROLE` picks the process inside the image.

| Role | What runs |
|---|---|
| `all-in-one` (default) | API, settlement worker and operations worker |
| `api` | Admission, management API and the console |
| `worker` | Settlement and ledger posting |
| `operations` | Alerts, jobs, imports and delivery |
| `migrate` | One-time database setup and migrations |
| `init` | Idempotent creation of the first organization |

The image runs as a non-root user with a read-only file system. `/healthz` says the process is alive. `/readyz` says the database is reachable and its schema is exactly the one the image expects. Every role fails closed on a missing, pending or unknown schema.

## Single server with Docker Compose

`compose.yaml` runs the production stack: PostgreSQL 17, a one-time `migrate` service, `api`, `worker` and `operations`. The API, worker and operations services wait for the migration to finish. Variables are documented in `.env.example`, and production start-up rejects weak default passwords. `usagegate init` generates the secrets and writes them to a file only you can read.

## An existing PostgreSQL

Use `compose.external-db.yaml` with:

- `USAGEGATE_DATABASE_URL` for the application role. It may point at PgBouncer in transaction mode.
- `USAGEGATE_LISTEN_DATABASE_URL`, a direct connection. It is required for credential invalidation.
- `USAGEGATE_OWNER_DSN` for the role that owns the schema and runs migrations.
- `USAGEGATE_PGBOUNCER=1` when you pool in transaction mode.

PostgreSQL 15 to 17 is supported. Put `sslmode=require` or `verify-full` in the connection strings. `usagegate doctor` checks reachability, version, that the server is a writable primary, the replication mode and the schema revision.

## Kubernetes (experimental)

The Helm chart in `charts/usagegate` deploys the application only and expects a PostgreSQL you already run. It includes autoscaling, disruption budgets, network policies, a migration job and monitoring resources. It passes `helm lint --strict`, renders for three value sets and validates against Kubernetes 1.30 schemas. **It is experimental and has never been installed on a real cluster.** Hook order and rollout behavior are not verified at run time, and its values can change. Use Docker Compose for anything you depend on.

## Backups, restores and upgrades

- `usagegate backup --verify --create` writes a dump and a manifest. `--verify` restores it into a scratch database and runs the financial audit.
- `usagegate upgrade` runs diagnostics, takes and verifies a backup, runs the migrations as one job, rolls out the new image, waits for `/readyz` and audits the ledger.
- A restore stops the services, loads the dump, migrates, **pauses admissions for every organization** and runs the audit. It refuses to resume if the audit fails. You resume deliberately, with your name and a reason, so a rewound database cannot quietly reopen budgets.
- SDK spools that were not yet shipped when the backup was taken keep their facts. Keep the spool directories, and the facts are replayed and de-duplicated after the restore.

## Other platforms

Docker Compose is the supported install. For another host, run the same image once per role and let `USAGEGATE_ROLE=migrate` finish before the others start. [DEPLOYMENT.md](https://github.com/Yazeedx0/usagegate/blob/development/docs/DEPLOYMENT.md) lists what to set, and has a guide for a DigitalOcean Droplet.

## Security defaults

Secrets are random and stored with owner-only permissions. The container drops all capabilities. Metrics are off unless you enable them. The console, API and demo load no external scripts, fonts or telemetry.

## For strict budgets

A strict budget is only as strong as your database durability. Use synchronous replication or a single node, fenced failover, a direct connection for `LISTEN`, and off-site backups. The server refuses strict admissions with `durability_unverified` when it cannot verify the durability mode. See [Failure semantics](https://github.com/Yazeedx0/usagegate/blob/development/docs/FAILURE_SEMANTICS.md) for the assumptions.
