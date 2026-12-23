#!/bin/sh
# Copies the shared registry of non-billable errors into the module.
set -eu
sdk=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cp "$sdk/../../packages/usagegate-core/src/usagegate_core/data/non_billable_registry.json" "$sdk/internal/data/"
