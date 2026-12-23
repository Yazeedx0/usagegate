#!/bin/sh
# Runs a command in the pinned Go toolchain container, with the repository mounted read-only except
# for sdks/go and testing/cross_language/go. Usage: scripts/go.sh go test ./...
set -eu
sdk=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
repo=$(CDPATH='' cd -- "$sdk/../.." && pwd)
workdir=${GO_WORKDIR:-sdks/go}
exec docker run --rm --init --cpus "${GO_CPUS:-4}" -m "${GO_MEMORY:-3g}" \
  -v "$repo:/repo:ro" -v "$sdk:/repo/sdks/go" \
  -v "$repo/testing/cross_language/go:/repo/testing/cross_language/go" \
  -v usagegate-go-cache:/go -v usagegate-go-build:/root/.cache/go-build \
  -e GOOS -e GOARCH -e CGO_ENABLED -e GOFLAGS \
  -w "/repo/$workdir" "golang:${GO_VERSION:-1.27}" "$@"
