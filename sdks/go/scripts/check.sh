#!/bin/sh
# Formats, vets and tests every Go module of this SDK. Run it inside the toolchain container:
# scripts/go.sh scripts/check.sh
set -eu
export USAGEGATE_REQUIRE_CONFORMANCE=1
modules=". ugopenai uganthropic examples ../../testing/cross_language/go"
# The packaging test installs the modules from the local module cache only, so fill it first.
for module in $modules; do (cd "$module" && go mod download); done
for module in $modules; do
	echo "== $module"
	(
		cd "$module"
		unformatted=$(gofmt -l .)
		[ -z "$unformatted" ] || { echo "not formatted: $unformatted"; exit 1; }
		go mod tidy -diff
		go vet ./...
		CGO_ENABLED=1 go test -race -count=1 ./...
	)
done
for target in darwin/arm64 darwin/amd64 linux/amd64 freebsd/amd64 windows/amd64; do
	CGO_ENABLED=0 GOOS=${target%/*} GOARCH=${target#*/} go build ./...
	echo "builds for $target"
done
