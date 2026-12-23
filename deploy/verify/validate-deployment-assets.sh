#!/usr/bin/env bash
# Validate the deployment assets locally with pinned tools in containers. Nothing is deployed and no
# cloud credentials are used.
#
#   deploy/verify/validate-deployment-assets.sh [compose|helm|prometheus|otel|shell|all]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HELM_IMAGE="alpine/helm:3.16.4"
KUBECONFORM_IMAGE="ghcr.io/yannh/kubeconform:v0.6.7-alpine"
PROMETHEUS_IMAGE="prom/prometheus:v3.5.0"
OTEL_IMAGE="otel/opentelemetry-collector-contrib:0.131.0"
SHELLCHECK_IMAGE="koalaman/shellcheck:stable"
KUBERNETES_VERSION="1.30.0"
CRD_SCHEMAS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
CPUS="${VALIDATE_CPUS:-1}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

pass=0
failed=0
step() { printf '\n== %s\n' "$*"; }
ok() { pass=$((pass + 1)); printf 'ok   %s\n' "$*"; }
bad() { failed=$((failed + 1)); printf 'FAIL %s\n' "$*"; }
run() { local name="$1"; shift; if "$@" >"$WORK/out" 2>&1; then ok "$name"; else bad "$name"; sed 's/^/     /' "$WORK/out" | tail -15; fi; }
refuses() { local name="$1"; shift; if "$@" >"$WORK/out" 2>&1; then bad "$name (was accepted)"; else ok "$name (refused)"; fi; }
docker_run() { docker run --rm --cpus "$CPUS" "$@"; }

check_compose() {
  step "compose config"
  local env="$WORK/compose.env"
  {
    echo "POSTGRES_PASSWORD=x"
    echo "USAGEGATE_API_KEY_PEPPER=$(printf '0123456789abcdef%.0s' 1 2 3 4)"
    echo "USAGEGATE_OWNER_PASSWORD=x"
    echo "USAGEGATE_APP_PASSWORD=x"
    echo "USAGEGATE_OWNER_DSN=postgresql://o:x@db.example.test/m"
    echo "USAGEGATE_DATABASE_URL=postgresql://a:x@db.example.test/m"
    echo "USAGEGATE_LISTEN_DATABASE_URL=postgresql://a:x@db.example.test/m"
    echo "USAGEGATE_IMAGE=registry.example.test/usagegate:0.1.0"
  } >"$env"
  for file in compose.yaml compose.external-db.yaml compose.demo.yaml; do
    run "$file" docker compose --env-file "$env" -f "$ROOT/$file" config -q
  done
}

helm_in() { docker_run -v "$ROOT/charts:/c:ro" "$HELM_IMAGE" "$@"; }

check_helm() {
  step "helm lint, template, schema validation"
  local chart=/c/usagegate values name
  mkdir -p "$WORK/render"
  for values in "$ROOT"/charts/usagegate/ci/*-values.yaml; do
    name="$(basename "$values" -values.yaml)"
    run "helm lint ($name)" helm_in lint "$chart" -f "/c/usagegate/ci/$(basename "$values")" --strict
    if helm_in template rel "$chart" -n usagegate -f "/c/usagegate/ci/$(basename "$values")" >"$WORK/render/$name.yaml" 2>"$WORK/out"; then
      ok "helm template ($name)"
    else
      bad "helm template ($name)"
      tail -5 "$WORK/out"
      continue
    fi
    run "kubeconform strict, Kubernetes $KUBERNETES_VERSION ($name)" docker_run -v "$WORK/render:/r:ro" "$KUBECONFORM_IMAGE" \
      -strict -summary -kubernetes-version "$KUBERNETES_VERSION" -schema-location default -schema-location "$CRD_SCHEMAS" "/r/$name.yaml"
  done
  refuses "no secret source" helm_in template r "$chart"
  refuses "inline secret without values" helm_in template r "$chart" --set secrets.create=true
  refuses "pepper that is not 64 hex characters" helm_in template r "$chart" --set secrets.create=true --set secrets.apiKeyPepper=zero
  refuses "backup without a DSN secret" helm_in template r "$chart" --set secrets.existingSecret=x --set backup.enabled=true
  refuses "headless init without a password secret" helm_in template r "$chart" --set secrets.existingSecret=x --set headlessInit.enabled=true
  refuses "unknown secrets key" helm_in template r "$chart" --set secrets.existingSecret=x --set secrets.bogus=1
}

check_prometheus() {
  step "promtool"
  local dir="$ROOT/deploy/observability/prometheus"
  run "promtool check rules" docker_run -v "$dir:/p:ro" --entrypoint promtool "$PROMETHEUS_IMAGE" check rules /p/usagegate.rules.yml
  run "promtool test rules" docker_run -v "$dir:/p:ro" --entrypoint promtool "$PROMETHEUS_IMAGE" test rules /p/usagegate.rules.test.yml
  run "promtool check config" docker_run -v "$dir/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
    -v "$dir/usagegate.rules.yml:/etc/prometheus/usagegate.rules.yml:ro" --entrypoint promtool "$PROMETHEUS_IMAGE" check config /etc/prometheus/prometheus.yml
}

check_otel() {
  step "opentelemetry collector validate"
  local file
  for file in collector collector.local; do
    run "otelcol validate ($file)" docker_run -e OTLP_ENDPOINT=otel.example.test:4317 -e USAGEGATE_API_TARGET=api:8000 \
      -v "$ROOT/deploy/observability/otel/$file.yaml:/c.yaml:ro" "$OTEL_IMAGE" validate --config=/c.yaml
  done
  refuses "collector without OTLP_ENDPOINT" docker_run -e USAGEGATE_API_TARGET=api:8000 \
    -v "$ROOT/deploy/observability/otel/collector.yaml:/c.yaml:ro" "$OTEL_IMAGE" validate --config=/c.yaml
}

check_shell() {
  step "shellcheck"
  run "shellcheck" docker_run -v "$ROOT:/mnt:ro" "$SHELLCHECK_IMAGE" /mnt/install.sh /mnt/deploy/build/build-images.sh \
    /mnt/deploy/build/update-base-digests.sh /mnt/deploy/verify/validate-deployment-assets.sh
}

case "${1:-all}" in
  compose) check_compose ;;
  helm) check_helm ;;
  prometheus) check_prometheus ;;
  otel) check_otel ;;
  shell) check_shell ;;
  all) check_compose; check_helm; check_prometheus; check_otel; check_shell ;;
  *) echo "unknown check: $1" >&2; exit 2 ;;
esac

printf '\n%d passed, %d failed\n' "$pass" "$failed"
[[ "$failed" -eq 0 ]]
