# Management API

Apply migrations with `uv run usagegate-server migrate` and USAGEGATE_OWNER_DSN.
Use the existing application DSN and pepper for the server. See /docs for request
schemas. Send a bearer key with admin scope. Management transactions check current
credential state again under a shared lock. Admission cache expiry retains D18 semantics.
An organization-wide admin is required except for node updates and child creation
inside the credential subtree. Dashboard sessions cannot authenticate API operations.

All paths below follow /v1/manage. Amounts are integer nano-USD. Change commands include
a non-empty reason and expected version, initially zero. Conflicts return 409.
Budget PUT is full replacement of mutable settings. Omitting escrow disables it and
omitting suspended resumes the node.

| Method and resource | Operation |
|---|---|
| PUT organization | Rename the authenticated organization |
| POST projects/{uuid} | Monthly node selected by the project tag equal to the UUID |
| POST budgets/{uuid} | Create a node with parent, name, selector, window, timezone and limit_nano. Use {"customer":"*"} for independent scopes |
| PUT budgets/{uuid} | Replace limit_nano, suspended and optional escrow with grant_nano, exact_threshold_nano and idle_seconds |
| PUT settings/{uuid} | Set a node threshold (1–100, fail_closed) or map a provider, external_id, timezone and delay_hours to an account UUID |
| POST credentials | Supply scopes, optional subtree, expires and replaces for atomic rotation. Save token from this response only |
| POST credentials/{key}/revoke | Revoke with version zero and reason |
| POST catalog/stage | Submit serialized M2 snapshot and optional reference snapshots |
| POST catalog/{fingerprint}/approve | Activate with current layer version. Approve an earlier candidate to roll back |
| POST reconciliation | Import a normalized invoice revision |
| POST reservations/{uuid}/writeoff | Confirm ID, current uncertain and provisional amounts and reason |
| POST reservations/{uuid}/estimates | Append E2 client estimate evidence (never a confirmed charge) |
| PUT plans/{uuid} | Create/update a subscription plan template (day/week/month limits, timezone, parent, strict) |
| PUT customers/{external_id} | Create/update customer plan, overrides, timezone or suspended state; materializes/syncs nodes |
| POST customers/bulk | Bulk create or versioned update up to 100,000 customers in one call |
| GET customers/{external_id} | Customer detail with plan, nodes, counters and configuration history |
| GET customers/{external_id}/usage | Customer spending history grouped by UTC day, provider and model |
| GET budgets/{uuid}/history | All SCD2 node versions and configuration audit history |

GET {resource} accepts q, limit (1–500), offset and order (asc or desc).
Resources include organizations, budgets, counters, requests, leases, attempts,
timeline, usage, ledger, entries, unpriced, audit, settings, alerts, deliveries,
credentials, analytics, holds, uncertain, findings and health. Collections are read-only projections. No posting mutation
is exposed. The generic search matches serialized rows and can scan large tables.

The scheduler in management.sync accepts a Feed of local M2 files and an interval.
Use the existing catalog fetch/build tooling for genai-prices and reference preparation.
Start schedule with a pool and an authenticated administrator from deployment wiring.
A read or validation failure records a synchronization failure and queues an alert.
Candidates require explicit approval. Activation validates layer compatibility.
Overrides must identify the authenticated organization. An activated catalog applies to
the next admission and settlement of every SDK; SDKs have no catalog to distribute.
Availability does not confer verified bounds.


Granular API-key scopes are available in addition to admin: budget_admin, customer_admin,
pricing_admin, reconciliation_admin, credential_admin, notification_admin, agent_admin and
operations_admin. Each management operation requires its matching scope (admin still grants all).
Active-window edits preserve previous counters, holds and escrow leases by assigning a new window
revision namespace; historical accounting is never rewritten. Bulk customer creation is lazy: no
per-customer budget node is created until first use, so importing 100,000 identities needs one
request rather than 100,000 configuration calls. Once a plan exists, admissions require a registered
active customer identity from the trusted admission/SDK context; suspended identities are denied.
