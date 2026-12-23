#!/usr/bin/env bash
# UsageGate one-command self-hosting installer.
#
# Local checkout:
#   ./install.sh                 # bundled PostgreSQL on http://localhost:8491
#   ./install.sh --mode demo     # disposable synthetic demo stack
#   ./install.sh --non-interactive --dir /opt/usagegate --port 8491
#
# Remote release (pinned assets with optional checksum verification):
#   curl -fsSL https://raw.githubusercontent.com/Yazeedx0/usagegate/development/install.sh \
#     | USAGEGATE_VERSION=v1.0.0 USAGEGATE_SHA256=<sha256> bash -s -- --non-interactive
#
# Docker is installed only when explicitly requested with --install-docker on Linux.
# Uninstall (destructive; removes the stack volumes and the configuration, keeps backups/):
#   ./install.sh --uninstall --yes --dir /opt/usagegate
set -euo pipefail

# Empty when piped (`curl ... | bash`): there is no script file, so nothing next to it is ours.
SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
INSTALL_DIR="${USAGEGATE_DIR:-$HOME/.usagegate}"
PORT="${USAGEGATE_PORT:-8491}"
MODE="single"
INSTALL_DOCKER=0
DRY_RUN=0
UNINSTALL=0
ASSUME_YES=0
PROJECT_OVERRIDE="${USAGEGATE_PROJECT_NAME:-}"
VERSION="${USAGEGATE_VERSION:-development}"
RELEASE_URL="${USAGEGATE_RELEASE_URL:-}"
EXPECTED_SHA256="${USAGEGATE_SHA256:-}"

usage() {
  cat <<'EOF'
Usage: install.sh [options]
  --dir PATH           installation directory (default: ~/.usagegate)
  --port PORT          dashboard/API port on 127.0.0.1 (default: 8491)
  --mode MODE          single | demo | external (default: single)
  --non-interactive    accepted for scripts (the installer never prompts)
  --install-docker     install Docker on Linux if missing (explicit opt-in)
  --version TAG        release tag to download when no checkout is present
  --dry-run            print actions without changing anything
  --project NAME       Compose project name (default: usagegate, demo: usagegate-demo)
  --uninstall          stop the stack and remove its volumes/config (keeps backups/)
  --yes                confirm --uninstall without a prompt
  -h, --help           show this help
EOF
}

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*"; }
run() {
  if [[ "$DRY_RUN" == "1" ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --mode) MODE="$2"; shift 2 ;;
    --non-interactive) shift ;; # accepted for scripts; the installer never prompts
    --install-docker) INSTALL_DOCKER=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    --project) PROJECT_OVERRIDE="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

case "$MODE" in
  single|demo|external) ;;
  *) die "--mode must be single, demo or external" ;;
esac
[[ "$PORT" =~ ^[0-9]+$ ]] || die "--port must be a number"
[[ -z "$PROJECT_OVERRIDE" || "$PROJECT_OVERRIDE" =~ ^[a-z0-9][a-z0-9_-]{0,39}$ ]] ||
  die "--project must be lower-case letters, digits, '-' or '_' (at most 40)"
[[ -n "$INSTALL_DIR" ]] || die "--dir must not be empty"

log "UsageGate installer"
log "  install dir: $INSTALL_DIR"
log "  mode:        $MODE"
log "  port:        $PORT"

env_value() { sed -n "s/^$1=//p" "$INSTALL_DIR/.env" | head -n 1; }

if [[ "$UNINSTALL" == "1" ]]; then
  # The directory is deleted below: accept only one this installer configured.
  RESOLVED="$(cd "$INSTALL_DIR" 2>/dev/null && pwd -P)" || die "$INSTALL_DIR does not exist"
  if [[ "$RESOLVED" == "/" || "$RESOLVED" == "$(cd "$HOME" && pwd -P)" || -e "$RESOLVED/.git" ]] ||
    ! grep -q '^USAGEGATE_PROJECT=' "$RESOLVED/.env" 2>/dev/null; then
    die "$INSTALL_DIR is not a UsageGate install directory; nothing was removed"
  fi
  PROJECT="$(env_value USAGEGATE_PROJECT)"
  if [[ "$ASSUME_YES" != "1" ]]; then
    if [[ -t 0 ]]; then
      printf 'This deletes the database and data volumes of project %s and the configuration in %s.\nBackups are kept. Type the project name to continue: ' "$PROJECT" "$RESOLVED"
      read -r ANSWER
      [[ "$ANSWER" == "$PROJECT" ]] || die "cancelled; nothing was removed"
    else
      die "refusing to delete project $PROJECT without confirmation; re-run with --yes (nothing was removed)"
    fi
  fi
  if command -v docker >/dev/null 2>&1 && [[ -f "$INSTALL_DIR/compose.yaml" ]]; then
    run docker compose --project-name "$PROJECT" --env-file "$INSTALL_DIR/.env" \
      -f "$INSTALL_DIR/compose.yaml" down -v --remove-orphans || true
  fi
  if [[ "$DRY_RUN" == "1" ]]; then
    log "[dry-run] would remove $INSTALL_DIR (keeping $INSTALL_DIR/backups)"
  else
    # Backups are the only copy of the financial history once the volumes are gone.
    find "$RESOLVED" -mindepth 1 -maxdepth 1 ! -name backups -exec rm -rf {} +
    if [[ -d "$RESOLVED/backups" ]] && [[ -n "$(ls -A "$RESOLVED/backups")" ]]; then
      log "Kept $RESOLVED/backups"
    else
      rm -rf "$RESOLVED"
    fi
  fi
  log "UsageGate uninstalled."
  exit 0
fi

# ------------------------------------------------------------------ prerequisites
if ! command -v docker >/dev/null 2>&1; then
  if [[ "$INSTALL_DOCKER" == "1" ]]; then
    if [[ "$(uname -s)" != "Linux" ]]; then
      die "--install-docker is supported on Linux only; install Docker Desktop manually"
    fi
    if [[ "$DRY_RUN" == "1" ]]; then
      log "[dry-run] would install Docker using the official get.docker.com script"
    else
      log "Installing Docker (official get.docker.com script)..."
      curl -fsSL https://get.docker.com -o /tmp/usagegate-get-docker.sh
      if [[ -n "$EXPECTED_SHA256" ]]; then
        log "Note: USAGEGATE_SHA256 verifies the UsageGate release, not get.docker.com."
      fi
      sh /tmp/usagegate-get-docker.sh
      rm -f /tmp/usagegate-get-docker.sh
    fi
  else
    die "Docker is not installed. Install Docker Engine/Desktop, or pass --install-docker on Linux."
  fi
fi
if ! docker compose version >/dev/null 2>&1; then
  die "Docker Compose v2 plugin is missing (https://docs.docker.com/compose/install/)."
fi

# ------------------------------------------------------------------ source/assets
SOURCE_ROOT=""
if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/compose.yaml" && -f "$SCRIPT_DIR/Dockerfile" ]]; then
  SOURCE_ROOT="$SCRIPT_DIR"
  log "Using local UsageGate checkout: $SOURCE_ROOT"
else
  if [[ -n "$RELEASE_URL" ]]; then
    URL="$RELEASE_URL"
  else
    URL="https://github.com/Yazeedx0/usagegate/archive/${VERSION}.tar.gz"
  fi
  if [[ "$DRY_RUN" == "1" ]]; then
    log "[dry-run] would download $URL into $INSTALL_DIR/source"
  else
    mkdir -p "$INSTALL_DIR"
    chmod 700 "$INSTALL_DIR"
    ARCHIVE="$INSTALL_DIR/release.tar.gz"
    log "Downloading release assets: $URL"
    curl -fsSL "$URL" -o "$ARCHIVE"
    if [[ -n "$EXPECTED_SHA256" ]]; then
      ACTUAL="$(sha256sum "$ARCHIVE" 2>/dev/null | awk '{print $1}' || shasum -a 256 "$ARCHIVE" | awk '{print $1}')"
      if [[ "$ACTUAL" != "$EXPECTED_SHA256" ]]; then
        rm -f "$ARCHIVE"
        die "release checksum mismatch (expected $EXPECTED_SHA256, got $ACTUAL)"
      fi
      log "Release checksum verified."
    else
      log "Warning: USAGEGATE_SHA256 was not provided; release archive checksum not verified."
    fi
    rm -rf "$INSTALL_DIR/source"
    mkdir -p "$INSTALL_DIR/source"
    tar -xzf "$ARCHIVE" -C "$INSTALL_DIR/source" --strip-components=1
    rm -f "$ARCHIVE"
    SOURCE_ROOT="$INSTALL_DIR/source"
  fi
fi

if [[ "$DRY_RUN" != "1" ]]; then
  mkdir -p "$INSTALL_DIR"
  chmod 700 "$INSTALL_DIR"
fi
TEMPLATE_DIR="$SOURCE_ROOT"
[[ -f "$TEMPLATE_DIR/.env.example" || "$DRY_RUN" == "1" ]] || die "missing .env.example template"

# Re-running keeps the existing configuration. The database volume was created with these
# passwords and API keys are hashed with this pepper, so new secrets would lock both out.
KEEP_ENV=0
if [[ -f "$INSTALL_DIR/.env" ]]; then
  KEEP_ENV=1
  INSTALLED_MODE="$(env_value USAGEGATE_MODE)"
  [[ "$INSTALLED_MODE" == "$MODE" ]] ||
    die "$INSTALL_DIR is a '$INSTALLED_MODE' install; pass --mode $INSTALLED_MODE or another --dir"
  PORT="$(env_value USAGEGATE_PORT)"
fi

if [[ "$MODE" == "external" && "$KEEP_ENV" == "0" ]]; then
  for var in USAGEGATE_DATABASE_URL USAGEGATE_LISTEN_DATABASE_URL USAGEGATE_OWNER_DSN \
             USAGEGATE_API_KEY_PEPPER; do
    [[ -n "${!var:-}" ]] || die "external mode requires $var in the environment"
  done
fi

DEFAULT_PROJECT="${PROJECT_OVERRIDE:-usagegate}"
[[ "$MODE" == "demo" && -z "$PROJECT_OVERRIDE" ]] && DEFAULT_PROJECT="usagegate-demo"
OSS_OPENSSL="openssl"
command -v openssl >/dev/null 2>&1 || die "openssl is required to generate secrets"
POSTGRES_PASSWORD="$($OSS_OPENSSL rand -hex 24)"
OWNER_PASSWORD="$($OSS_OPENSSL rand -hex 24)"
APP_PASSWORD="$($OSS_OPENSSL rand -hex 24)"
API_KEY_PEPPER="$($OSS_OPENSSL rand -hex 32)"
BOOTSTRAP_TOKEN="$($OSS_OPENSSL rand -hex 24)"

# Render .env from the single-source template (mode 0600), never printing secrets.
render_env() {
  local target="$1"
  local tmp
  tmp="$(mktemp "${target}.XXXXXX")"
  while IFS= read -r line || [[ -n "$line" ]]; do
    case "$line" in
      USAGEGATE_MODE=*) printf 'USAGEGATE_MODE=%s\n' "$MODE" ;;
      USAGEGATE_PROJECT=*) printf 'USAGEGATE_PROJECT=%s\n' "$DEFAULT_PROJECT" ;;
      USAGEGATE_CPUSET=*) printf 'USAGEGATE_CPUSET=%s\n' "${USAGEGATE_CPUSET:-}" ;;
      USAGEGATE_PORT=*) printf 'USAGEGATE_PORT=%s\n' "$PORT" ;;
      USAGEGATE_ENV=*) if [[ "$MODE" == "demo" ]]; then printf 'USAGEGATE_ENV=demo\n'; else printf 'USAGEGATE_ENV=production\n'; fi ;;
      USAGEGATE_IMAGE=*) printf 'USAGEGATE_IMAGE=%s\n' "${USAGEGATE_IMAGE:-usagegate:local}" ;;
      POSTGRES_PASSWORD=*) printf 'POSTGRES_PASSWORD=%s\n' "$POSTGRES_PASSWORD" ;;
      USAGEGATE_OWNER_PASSWORD=*) printf 'USAGEGATE_OWNER_PASSWORD=%s\n' "${USAGEGATE_OWNER_PASSWORD:-$OWNER_PASSWORD}" ;;
      USAGEGATE_APP_PASSWORD=*) printf 'USAGEGATE_APP_PASSWORD=%s\n' "${USAGEGATE_APP_PASSWORD:-$APP_PASSWORD}" ;;
      USAGEGATE_API_KEY_PEPPER=*) printf 'USAGEGATE_API_KEY_PEPPER=%s\n' "${USAGEGATE_API_KEY_PEPPER:-$API_KEY_PEPPER}" ;;
      USAGEGATE_BOOTSTRAP_TOKEN=*) printf 'USAGEGATE_BOOTSTRAP_TOKEN=%s\n' "$BOOTSTRAP_TOKEN" ;;
      USAGEGATE_DATABASE_URL=*) [[ "$MODE" == "external" ]] && printf 'USAGEGATE_DATABASE_URL=%s\n' "${USAGEGATE_DATABASE_URL:-}" || printf '%s\n' "$line" ;;
      USAGEGATE_LISTEN_DATABASE_URL=*) [[ "$MODE" == "external" ]] && printf 'USAGEGATE_LISTEN_DATABASE_URL=%s\n' "${USAGEGATE_LISTEN_DATABASE_URL:-}" || printf '%s\n' "$line" ;;
      USAGEGATE_OWNER_DSN=*) [[ "$MODE" == "external" ]] && printf 'USAGEGATE_OWNER_DSN=%s\n' "${USAGEGATE_OWNER_DSN:-}" || printf '%s\n' "$line" ;;
      USAGEGATE_EXTERNAL_ADMIN_DSN=*) [[ "$MODE" == "external" ]] && printf 'USAGEGATE_EXTERNAL_ADMIN_DSN=%s\n' "${USAGEGATE_EXTERNAL_ADMIN_DSN:-}" || printf '%s\n' "$line" ;;
      *) printf '%s\n' "$line" ;;
    esac
  done < "$TEMPLATE_DIR/.env.example" > "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$target"
}

render_compose() {
  local template="$1"
  local target="$2"
  python3 - "$template" "$target" "$SOURCE_ROOT" <<'PY'
import sys
from pathlib import Path
template, target, root = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
text = template.read_text().replace("context: .", f"context: {root}")
target.write_text(text)
target.chmod(0o600)
PY
}

if [[ "$DRY_RUN" == "1" ]]; then
  if [[ "$KEEP_ENV" == "1" ]]; then
    log "[dry-run] would keep $INSTALL_DIR/.env"
  else
    log "[dry-run] would write $INSTALL_DIR/.env (0600) with generated secrets"
  fi
  log "[dry-run] would write $INSTALL_DIR/compose.yaml"
  log "[dry-run] would run docker compose up -d --build and wait for /readyz"
  exit 0
fi

if [[ "$KEEP_ENV" == "1" ]]; then
  log "Keeping the existing configuration and secrets in $INSTALL_DIR/.env (port $PORT)"
else
  log "Generating configuration and secrets..."
  render_env "$INSTALL_DIR/.env"
fi
case "$MODE" in
  demo) render_compose "$SOURCE_ROOT/compose.demo.yaml" "$INSTALL_DIR/compose.yaml" ;;
  external) render_compose "$SOURCE_ROOT/compose.external-db.yaml" "$INSTALL_DIR/compose.yaml" ;;
  *) render_compose "$SOURCE_ROOT/compose.yaml" "$INSTALL_DIR/compose.yaml" ;;
esac

PROJECT="$(env_value USAGEGATE_PROJECT)"

log "Starting UsageGate (migration job + PostgreSQL + API + workers)..."
docker compose --project-name "$PROJECT" --env-file "$INSTALL_DIR/.env" \
  -f "$INSTALL_DIR/compose.yaml" up -d --build --remove-orphans

READY=0
for _ in $(seq 1 120); do
  if curl -fsS "http://127.0.0.1:${PORT}/readyz" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 1
done
if [[ "$READY" != "1" ]]; then
  docker compose --project-name "$PROJECT" --env-file "$INSTALL_DIR/.env" \
    -f "$INSTALL_DIR/compose.yaml" logs --tail 80 >&2 || true
  die "UsageGate did not become ready at http://localhost:${PORT}/readyz"
fi

log "✓ Configuration generated"
log "✓ Secure secrets generated (0600)"
log "✓ Migrations applied"
log "✓ Workers started"
log "✓ Dashboard ready"
log ""
log "Dashboard   http://localhost:${PORT}"
if [[ "$MODE" == "demo" ]]; then
  log "Demo credentials:"
  docker compose --project-name "$PROJECT" --env-file "$INSTALL_DIR/.env" \
    -f "$INSTALL_DIR/compose.yaml" run --rm --no-deps --entrypoint cat init \
    /run/usagegate/demo.json || true
else
  log "First admin: http://localhost:${PORT}/setup (bootstrap token in $INSTALL_DIR/.env)"
fi
log ""
log "Next: usagegate status --dir $INSTALL_DIR"
log "      usagegate doctor --dir $INSTALL_DIR"
log "Uninstall: ./install.sh --uninstall --yes --dir $INSTALL_DIR"
