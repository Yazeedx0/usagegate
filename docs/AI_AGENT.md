# FinOps assistant

The local scripted interpreter handles Arabic and English keywords for summary,
comparison, remaining budget, uncertain exposure and a double-volume estimate.
Select the reporting interval explicitly. A keyword miss falls back to confirmed
spend. There is no persistent chat memory. Attribution rows and retry costs come
from the database. A retry coinciding with a spike is evidence of cost, not proof
of the underlying failure. The capacity estimate divides available capacity by
mean daily spending over preceding days. It requires seven active days, excludes
today and assumes no reset. The observed daily range is descriptive.

For optional model classification, construct dashboard.interpreter.GuardedInterpreter
with a UsageGate AsyncClient, compatible provider SDK client, provider ID, model
and timeout. Register it at app.state.interpreters[organization_uuid] only after
explicit approval for that tenant. The deployment must configure a dedicated budget
with selector {"service":"usagegate-finops"}, restrict the client's admit/ingest key
to it and provision the local spool. Use the [SDK guide](SDK_GUIDE.md) for a compatible
local endpoint and model pricing. Validate the client’s tenant before registration.
The application cannot independently attest that deployment wiring. No live
provider was used in testing.

POST ask sends only the question and static classification instructions. One
guarded call is bounded by the timeout and 64 output tokens. Only validated
intent and language fields affect deterministic output. The model cannot execute
actions. Do not paste secrets into questions. The local scripted fallback and
dashboard do not require any provider credentials.

The explicit action form supports percentage increases or reductions, pause,
resume and utilization threshold. Percentage changes round down to integer
nano-USD. The review page includes the node UUID and expected version. A saved
proposal expires after five minutes. The approving session must match the tenant
and user. Approval and mutation commit together. The audit uniqueness constraint
prevents replay.

Backend completion extends the typed read tools with notifications diagnostics, E2 estimates and
reconciliation history. Operator proposals now also support exact set_limit, customer plan
transition, customer override, customer suspend/resume and alert acknowledgement/resolution, all
with explicit version checks and approval. Deterministic contract tests drive the real provider SDK
through a local transport and real UsageGate admission without paid calls. Live model evaluation
still requires operator authorization.
