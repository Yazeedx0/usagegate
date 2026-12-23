# Provider reconciliation

The billing.sources readers support paginated [OpenAI organization reports](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage),
[Anthropic legacy cost and message usage reports](https://platform.claude.com/docs/en/manage-claude/usage-cost-api)
and rows from [Google Cloud Billing exports](https://docs.cloud.google.com/billing/docs/how-to/export-data-bigquery-tables/standard-usage).
OpenAI cost amounts are USD. Anthropic legacy USD amounts use cents. The Google
adapter expects export_id, currency, cost and credits. Assign a stable export key
and filter the project, service and period before importing. CSV columns are
id,currency,amount,kind with USD decimals and kind credit for credits.
Reader calls require operator-provided credentials. No live report was fetched.

Map one exclusive account per provider. POST normalized evidence to
/v1/manage/reconciliation using the account UUID, local day, invoice revision, version,
reason, complete and exclusive flags and lines with source_id, signed nano and credit.
Repeated identical lines collapse, conflicting duplicates fail. The service compares
the local calendar interval after the delay with confirmed reservation charges.
An identical latest run returns the previous result. Corrected evidence needs the
current version. Changing the account mapping for a reconciled scope is refused.

For E3, delta equals provider total minus certain charges. Compare the absolute
delta to epsilon_nano for classification. The journal also accounts for existing
provisionals. Corrections reverse the prior adjustment before posting a replacement.
Investigate missing coverage, unmetered keys and price drift separately. A difference
alone does not prove any cause or support allocating a customer charge.

Only request resolve_zero after confirming all traffic is known, equal pricing,
complete final coverage, no discounts, credits or offsetting errors, the same time
basis and nonnegative unknown components. Record this in coverage_attestation and
set gross_without_discounts. The server also rejects negative or excessive residuals,
pending or quarantined inbox facts, unpriced attempts and held reservations.
A successful resolution uses the existing settlement function. Coverage declarations
are operator assertions. Do not use this procedure for overlapping accounts,
late-reporting scopes or mixed time bases. Rerun after late evidence.

Operator write-off requires confirm_reservation, expected_uncertain,
expected_provisional, version zero and justification in reason. E1 usage still follows
the ingestion path. E2 client evidence and E4 experiments cannot originate an E3
customer allocation. E2 client estimates are stored as append-only evidence through
POST /v1/manage/reservations/{rid}/estimates and are never converted into confirmed provider
charges; estimate-only requests are marked client_estimate_only with exposure remaining uncertain.
Recovery of previously unpriced E1 usage after a reconciliation run coordinates a new
reconciliation version that reverses and replaces the prior aggregate adjustment. Late E1 evidence,
corrected invoices, credit reversals, duplicate imports and previously unresolved usage are covered
by tests/test_m10_completion.py and tests/test_b7_reconciliation.py.
