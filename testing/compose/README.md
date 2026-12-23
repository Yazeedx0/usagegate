# M3 local PostgreSQL stacks

`postgres.yml` provides a durable single-node PostgreSQL 15/16/17 target (select with
`POSTGRES_VERSION`). The optional `pgbouncer` profile provides transaction-mode pooling for local
experiments. The local pool uses SCRAM for the application role. Use URL-safe development passwords.

```bash
export POSTGRES_PASSWORD='local-development-only'
export USAGEGATE_OWNER_PASSWORD="$(openssl rand -hex 24)"
export USAGEGATE_APP_PASSWORD="$(openssl rand -hex 24)"
docker compose -f testing/compose/postgres.yml up -d --wait postgres
# Create cluster roles and the schema as a superuser, then migrate as usagegate_owner.
uv run usagegate-server bootstrap --admin-dsn "postgresql://postgres:${POSTGRES_PASSWORD}@127.0.0.1:5432/usagegate" --database usagegate
uv run usagegate-server migrate --owner-dsn "postgresql://usagegate_owner:${USAGEGATE_OWNER_PASSWORD}@127.0.0.1:5432/usagegate"
docker compose -f testing/compose/postgres.yml --profile pgbouncer up -d
export USAGEGATE_LISTEN_DATABASE_URL="postgresql://usagegate_app:${USAGEGATE_APP_PASSWORD}@127.0.0.1:5432/usagegate"
export USAGEGATE_DATABASE_URL="postgresql://usagegate_app:${USAGEGATE_APP_PASSWORD}@127.0.0.1:6432/usagegate"
export USAGEGATE_PGBOUNCER=1
export USAGEGATE_API_KEY_PEPPER="$(openssl rand -hex 32)"
uv run usagegate-server serve
```

`serve` reads `USAGEGATE_DATABASE_URL` (pool; may go through PgBouncer),
`USAGEGATE_LISTEN_DATABASE_URL` (credential-invalidation `LISTEN`; must reach PostgreSQL
directly, because transaction-mode PgBouncer does not deliver notifications),
`USAGEGATE_API_KEY_PEPPER` (hex, at least 32 bytes; keep it stable, since changing it
invalidates every issued key), `USAGEGATE_PGBOUNCER`, and optionally
`USAGEGATE_POOL_MIN_SIZE` / `USAGEGATE_POOL_MAX_SIZE`. Invalid configuration stops startup.

The test harness normally creates a disposable container automatically. Set
`USAGEGATE_TEST_ADMIN_DSN` to use a disposable cluster superuser DSN (the harness rotates cluster-wide role passwords), `USAGEGATE_TEST_PG_VERSION=15|16|17`
to select the Docker image, and `USAGEGATE_REQUIRE_POSTGRES=1` to make an unavailable database a
failure rather than a skipped test. The PgBouncer integration test uses one shared server
connection, which is the worst case for transaction-local tenant-context leakage.
