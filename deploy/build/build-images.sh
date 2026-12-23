#!/usr/bin/env bash
# Build the UsageGate application image for one or more platforms.
#
#   deploy/build/build-images.sh                       # linux/amd64 + linux/arm64, OCI archive
#   deploy/build/build-images.sh --platforms linux/arm64 --load   # into the local Docker store
#   deploy/build/build-images.sh --push --image ghcr.io/ORG/usagegate   # registry push (explicit)
#
# Nothing is pushed unless --push is given. Without --push or --load the result is an OCI archive
# under dist/images/, which `docker buildx imagetools inspect` and skopeo can read.
# A multi-platform image cannot be loaded into the classic Docker image store, hence the archive.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="usagegate"
PLATFORMS="linux/amd64,linux/arm64"
VERSION=""
BUILDER=""
PUSH=0
LOAD=0
LATEST=0

usage() {
  cat <<'USAGE'
Usage: build-images.sh [options]
  --image NAME         repository name for the tags (default: usagegate)
  --version X.Y.Z      image version (default: version of packages/usagegate-server)
  --platforms LIST     comma-separated buildx platforms (default: linux/amd64,linux/arm64)
  --builder NAME       buildx builder to use (default: the current one)
  --load               load a single-platform image into the local Docker store
  --push               push to the registry named by --image (requires a prior docker login)
  --latest             also tag :latest (refused for pre-release versions)
  -h, --help           show this help
USAGE
}

die() { printf 'error: %s\n' "$*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --image) IMAGE="$2"; shift 2 ;;
    --version) VERSION="$2"; shift 2 ;;
    --platforms) PLATFORMS="$2"; shift 2 ;;
    --builder) BUILDER="$2"; shift 2 ;;
    --load) LOAD=1; shift ;;
    --push) PUSH=1; shift ;;
    --latest) LATEST=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

command -v docker >/dev/null 2>&1 || die "docker is required"
docker buildx version >/dev/null 2>&1 || die "docker buildx is required"
[[ "$PUSH" == 1 && "$LOAD" == 1 ]] && die "--push and --load are mutually exclusive"
if [[ "$LOAD" == 1 && "$PLATFORMS" == *,* ]]; then
  die "--load needs exactly one platform"
fi

if [[ -z "$VERSION" ]]; then
  VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "$ROOT/packages/usagegate-server/pyproject.toml" | head -n 1)"
fi
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+([-.][0-9A-Za-z.]+)?$ ]] || die "version $VERSION is not semantic"

REVISION="$(git -C "$ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
# A tree with uncommitted changes must not claim to be the commit it started from.
if [[ "$REVISION" != unknown ]] && [[ -n "$(git -C "$ROOT" status --porcelain 2>/dev/null)" ]]; then
  REVISION="${REVISION}-dirty"
fi
EPOCH="$(git -C "$ROOT" log -1 --format=%ct 2>/dev/null || date +%s)"
CREATED="$(date -u -r "$EPOCH" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d "@$EPOCH" +%Y-%m-%dT%H:%M:%SZ)"

TAGS=(-t "$IMAGE:$VERSION" -t "$IMAGE:$VERSION-${REVISION:0:12}")
if [[ "$LATEST" == 1 ]]; then
  [[ "$VERSION" == *-* ]] && die "a pre-release version must not move :latest"
  TAGS+=(-t "$IMAGE:latest")
fi

ARGS=(buildx build "${BUILDER:+--builder=$BUILDER}" --file "$ROOT/Dockerfile"
  --platform "$PLATFORMS"
  --build-arg "USAGEGATE_VERSION=$VERSION" --build-arg "VCS_REF=$REVISION"
  --build-arg "BUILD_DATE=$CREATED" "${TAGS[@]}")
# Drop the empty element produced by an unset --builder.
CLEAN=()
for item in "${ARGS[@]}"; do [[ -n "$item" ]] && CLEAN+=("$item"); done

if [[ "$PUSH" == 1 ]]; then
  CLEAN+=(--push --sbom=true --provenance=mode=max)
elif [[ "$LOAD" == 1 ]]; then
  CLEAN+=(--load)
else
  mkdir -p "$ROOT/dist/images"
  CLEAN+=(--output "type=oci,dest=$ROOT/dist/images/usagegate-$VERSION.oci.tar")
fi

printf 'Building %s (%s) for %s\n' "$IMAGE:$VERSION" "${REVISION:0:12}" "$PLATFORMS"
docker "${CLEAN[@]}" "$ROOT"
