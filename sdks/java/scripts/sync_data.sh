#!/bin/sh
# Copies the registry of rejections that are proven to be free into the core module. It is the only
# data of the SDK: the server has the prices and the token rules.
set -eu
sdk=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cp "$sdk/../../packages/usagegate-core/src/usagegate_core/data/non_billable_registry.json" \
	"$sdk/core/src/main/resources/io/github/yazeedx0/usagegate/internal/"
