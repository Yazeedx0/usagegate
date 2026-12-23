#!/bin/sh
set -eu
cd "$(dirname "$0")/../.."
export COMPOSE_PROJECT_NAME="ugbench$(openssl rand -hex 6)"
export COMPOSE_FILE=testing/compose/benchmark.yml
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
trap 'docker compose down -v' EXIT
docker compose up -d --wait
export BENCH_DSN="postgresql://postgres:$POSTGRES_PASSWORD@$(docker compose port postgres 5432)/postgres"
export PYTHONPATH="packages/usagegate-server/tests:."
set -- uv run --locked python -u -m testing.bench.open_loop "$@"
if command -v caffeinate >/dev/null 2>&1; then
  set -- caffeinate -i "$@"
fi
"$@"
