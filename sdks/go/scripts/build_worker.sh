#!/bin/sh
# Builds the worker of testing/cross_language/go for this machine and prints its path. Uses the
# installed Go toolchain, or Docker if there is none.
set -eu
sdk=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
target=$(CDPATH='' cd -- "$sdk/../../testing/cross_language/go" && pwd)
case $(uname -m) in arm64 | aarch64) GOARCH=arm64 ;; *) GOARCH=amd64 ;; esac
GOOS=$(uname -s | tr '[:upper:]' '[:lower:]')
export GOOS GOARCH CGO_ENABLED=0
mkdir -p "$target/.build"
if command -v go >/dev/null 2>&1; then
	(cd "$target" && go build -o .build/worker .)
else
	GO_WORKDIR=testing/cross_language/go "$sdk/scripts/go.sh" go build -p 2 -o .build/worker .
fi
echo "$target/.build/worker"
