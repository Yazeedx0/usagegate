// Package data embeds the registry of provider errors that are never billed. All UsageGate SDKs
// share it. scripts/sync_data.sh refreshes the file.
package data

import _ "embed"

// NonBillable is non_billable_registry.json.
//
//go:embed non_billable_registry.json
var NonBillable []byte
