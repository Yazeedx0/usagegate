// Domain shapes returned by the UsageGate API. Request/response bodies with OpenAPI schemas are
// re-exported from the generated file. The `/v1/records/{resource}` rows are typed as
// `dict[str, Any]` in OpenAPI; their shapes below were captured from the real server
// (projections of the named tables). This is a gap in the API contract.
// Monetary fields ending in `_nano` are decimal strings.

import type { components } from "./schema.gen";

type Schemas = components["schemas"];
export type Identity = Schemas["Identity"];
export type BrowserSession = Schemas["BrowserSession"];
export type PeriodInput = Schemas["Period"];
export type ReportPoint = Schemas["Point"];
export type Report = Schemas["Report"];
export type Group = NonNullable<PeriodInput["group"]>;

export type NanoString = string;
export type Iso = string;

export type ReservationState =
  | "HELD"
  | "DENIED"
  | "SETTLED_EXACT"
  | "PARTIAL"
  | "RELEASED"
  | "UNCERTAIN"
  | "PROVISIONAL"
  | "SETTLED_RESOLVED";

export interface Totals {
  /** Calls only: a client lease is counted capacity, not a request (ADR-0023). */
  requests: number;
  denied: number;
  accepted: number;
  holds: number;
  unpriced: number;
  confirmed_nano: NanoString;
  uncertain_nano: NanoString;
  provisional_nano: NanoString;
  cost_per_accepted_nano: string | null;
  latest_request: Iso | null;
  /** ADR-0024: requests whose archived detail was dropped. Their amount is not in the sums above. */
  requests_without_detail?: number;
  nano_without_detail?: NanoString;
}

export interface CapacityRow {
  node_id: string;
  parent_id: string | null;
  name: string;
  version: number;
  window_kind: string;
  suspended: boolean;
  scope_key: string | null;
  window_end: Iso | null;
  limit_nano: NanoString;
  held_nano: NanoString;
  spent_nano: NanoString;
  uncertain_nano: NanoString;
  escrow_nano: NanoString;
  remaining_nano: NanoString;
  utilization_percent: string | null;
}

export interface Overview {
  as_of: Iso;
  current: Totals;
  previous: Totals;
  capacity: CapacityRow[] | null;
}

export interface ChainLink {
  node_id: string;
  scope_key: string;
  window_id: string;
}

export interface RequestRow {
  reservation_id: string;
  logical_call_id: string | null;
  org_id: string;
  api: string;
  provider: string;
  model_requested: string;
  tags: Record<string, string>;
  chain: ChainLink[];
  flags: string[];
  state: ReservationState;
  created_at: Iso;
  terminal_at: Iso | null;
  uncertain_at: Iso | null;
  deadline: Iso | null;
  bound_nano: NanoString;
  bound_quality: string;
  hold_nano: NanoString;
  charged_nano: NanoString;
  uncertain_nano: NanoString;
  provisional_nano: NanoString;
  written_off_nano: NanoString;
  overdraft_nano: NanoString;
  denied_node: string | null;
  denied_reason: string | null;
  resolution: string | null;
  durability_mode: string | null;
  declared_attempts: number | null;
  abandoned: boolean;
}

export interface TransitionRow {
  reservation_id: string;
  seq: number;
  at: Iso;
  from_state: ReservationState | null;
  to_state: ReservationState;
  cause_kind: string;
  cause_id: string | null;
  detail: Record<string, unknown> | null;
}

export interface PricingLine {
  exact: string;
  rule_id: string;
  dimension: string;
  multiplier_ids: string[];
}

export interface PricingRecord {
  lines: PricingLine[];
  model: string;
  provider: string;
  catalogs: { version: string; catalog_id: string; fingerprint: string }[];
  quantities: Record<string, number>;
  exact_total: string;
  settled_nanos: number | string;
  billing_attributes?: Record<string, string>;
}

export interface UsageRecord {
  api: string;
  model: string;
  source: string;
  status: string;
  unknown: string[];
  provider: string;
  confirmed: Record<string, number>;
  estimated: Record<string, number>;
  lower_bounds: Record<string, number>;
  occurred_at: Iso;
}

export interface AttemptRow {
  reservation_id: string;
  attempt_no: number;
  intent_id: string;
  provider: string;
  outcome: string | null;
  started_at: Iso | null;
  finished_at: Iso | null;
  http_status: number | null;
  error_class: string | null;
  posted_nano: NanoString | null;
  charged_nano: NanoString | null;
  unpriced_code: string | null;
  usage: UsageRecord | null;
  pricing: PricingRecord | null;
}

export type EvidenceClass = "E1" | "E3" | "provisional_policy" | "operator";

export interface JournalRow {
  journal_id: string;
  posted_at: Iso;
  effective_at: Iso;
  source_kind: "event" | "policy" | "operator" | "correction";
  source_id: string;
  reason: string;
  evidence_class: EvidenceClass;
  reservation_id: string | null;
  correction_of: string | null;
}

export interface PostingRow {
  journal_id: string;
  leg: number;
  account_id: string;
  account_kind?: string | null;
  account_ref?: string | null;
  amount_nano: NanoString;
  reservation_id: string | null;
  attempt_no: number | null;
  pricing: PricingRecord | null;
  exact_amount: string | null;
}

export interface RequestDetail {
  request: RequestRow;
  reservation_transitions: TransitionRow[];
  attempts: AttemptRow[];
  journal: JournalRow[];
  postings: PostingRow[];
  /** Set when the request detail was moved to the retention archive (ADR-0024). */
  archived_at?: Iso | null;
}

export interface BudgetNodeRow {
  node_id: string;
  parent_id: string | null;
  name: string;
  version: number;
  selector: Record<string, string>;
  strict: boolean;
  suspended: boolean;
  window_kind: "day" | "week" | "month" | "lifetime" | "fixed" | string;
  window_tz: string;
  window_anchor: Iso | null;
  window_seconds: number | null;
  /** Increments when the window definition changes; counters of revision n end in `:rn`. */
  window_revision?: number;
  limit_nano: NanoString;
  escrow: "on" | "off" | string;
  escrow_grant_nano: NanoString | null;
  escrow_idle_seconds: number | null;
  escrow_exact_threshold_nano: NanoString | null;
  /** What calls may do while admission is unavailable (ADR-0013, ADR-0023). Absent on older servers. */
  failure_policy?: FailurePolicy;
  fail_open_acknowledged?: boolean;
  client_lease_amount_nano?: NanoString | null;
  client_lease_ttl_seconds?: number | null;
  client_lease_max_percent?: number | null;
  valid_from: Iso;
  valid_to: Iso | null;
}

export interface CounterRow {
  node_id: string;
  scope_key: string;
  window_id: string;
  window_start: Iso | null;
  window_end: Iso | null;
  limit_nano: NanoString;
  held_nano: NanoString;
  spent_nano: NanoString;
  uncertain_nano: NanoString;
  provisional_nano: NanoString;
  escrow_nano: NanoString;
  escrow_on: boolean;
  suspended: boolean;
  config_version: number;
}

export interface UncertainRow {
  reservation_id: string;
  provider: string;
  model_requested: string;
  state: ReservationState;
  created_at: Iso;
  uncertain_at: Iso | null;
  charged_nano: NanoString;
  uncertain_nano: NanoString;
  provisional_nano: NanoString;
  flags: string[];
}

export interface HoldRow {
  reservation_id: string;
  provider: string;
  model_requested: string;
  created_at: Iso;
  hold_nano: NanoString;
  deadline: Iso | null;
  chain: ChainLink[];
}

export interface WorkerHeartbeatRow {
  worker: string;
  kind: string;
  at: Iso;
  age_seconds: number;
  detail: Record<string, unknown>;
}

export interface HealthRow {
  mode: string;
  backlog: number;
  strict_ok: boolean;
  assumptions: string[];
  escrow_nano: NanoString;
  audit_findings: number;
  last_spool_contact: Iso | null;
  active_reservations: number;
  oldest_pending_seconds: number | null;
  facts_posted_last_minute: number;
  failed_jobs?: number;
  admissions_last_minute?: number | null;
  admission_database_p50_us?: number | null;
  admission_database_p95_us?: number | null;
  admission_database_p99_us?: number | null;
  ingestion_lag_p95_ms?: number | null;
  settlements_last_minute?: number;
  escrow_utilization_percent?: string | null;
  topology_changes?: number;
  last_topology_change_at?: Iso | null;
  worker_heartbeats?: WorkerHeartbeatRow[];
  active_workers?: number;
  db_time?: Iso;
}

export interface JobRow {
  id: string;
  kind: string;
  actor: string;
  args: Record<string, unknown>;
  status: "pending" | "running" | "done" | "failed" | string;
  attempts: number;
  updated: Iso;
  available: Iso;
  result: Record<string, unknown> | null;
}

export interface AuditRow {
  actor: string;
  reason: string;
  target: string;
  version: number;
  resource: string;
  changed_at: Iso;
  previous: Record<string, unknown> | null;
  configuration: Record<string, unknown>;
}

export interface AlertRow {
  alert_id: string;
  kind: string;
  payload: Record<string, unknown>;
  dedup_key: string;
  created_at: Iso;
  delivered_at: Iso | null;
}

export interface DeliveryRow {
  alert_id: string;
  channel: string;
  attempt: number;
  sent: boolean;
  at_time: Iso;
  retry_at: Iso | null;
  error_kind?: string | null;
  status_code?: number | null;
  delivered_at?: Iso | null;
  kind?: string;
}

export interface RedriveRow {
  redrive_id: string;
  alert_id: string;
  channel: string;
  requested_at: Iso;
  consumed_at: Iso | null;
  actor: string;
  reason: string;
}

export interface NotificationChannelDiagnostic {
  target: string;
  enabled: boolean;
  version: number;
  delivery: {
    channel?: string;
    attempts?: number;
    delivered?: number;
    failed?: number;
    terminal_failed?: number;
    last_attempt?: Iso | null;
    next_retry?: Iso | null;
    last_error?: string | null;
    last_status_code?: number | null;
  };
}

export interface NotificationDeliveryDiagnostic {
  channel: string;
  attempts: number;
  delivered: number;
  failed: number;
  terminal_failed: number;
  last_attempt: Iso | null;
  next_retry: Iso | null;
  last_error: string | null;
  last_status_code: number | null;
}

export interface NotificationDiagnostics {
  channels: NotificationChannelDiagnostic[];
  deliveries: NotificationDeliveryDiagnostic[];
  totals: {
    alerts: number;
    delivered: number;
    pending_redrives: number;
    failed_attempts: number;
  };
}

export interface PlanRow {
  org_id: string;
  plan_id: string;
  version: number;
  name: string;
  timezone: string;
  day_limit_nano: NanoString | null;
  week_limit_nano: NanoString | null;
  month_limit_nano: NanoString | null;
  strict: boolean;
  parent_id: string | null;
  /** Policy of the budgets this plan creates; absent on older servers (means fail_closed). */
  failure?: FailureRuleRow | null;
  valid_from: Iso | null;
  valid_to: Iso | null;
}

export interface CustomerRow {
  org_id: string;
  customer_id: string;
  external_id: string;
  plan_id: string;
  version: number;
  status: "active" | "suspended";
  timezone: string | null;
  overrides: { day?: number | string; week?: number | string; month?: number | string };
  created_at: Iso;
  updated_at: Iso;
}

export interface CustomerNodeRow {
  window_kind: "day" | "week" | "month";
  node_id: string;
  version: number;
  name: string;
  limit_nano: NanoString;
  node_window?: string;
  window_tz?: string;
  strict?: boolean;
  suspended?: boolean;
  valid_from?: Iso;
  counters?: CounterRow[];
}

export interface CustomerHistoryRow {
  version: number;
  actor: string;
  reason: string;
  changed_at: Iso;
  previous: Record<string, unknown> | null;
  configuration: Record<string, unknown>;
}

export interface CustomerDetail {
  customer: CustomerRow;
  plan: PlanRow | null;
  nodes: CustomerNodeRow[];
  history: CustomerHistoryRow[];
}

export interface CustomerUsagePoint {
  bucket_day: string;
  provider: string;
  model: string;
  requests: number;
  confirmed_nano: NanoString;
  provisional_nano: NanoString;
  uncertain_nano: NanoString;
  held_nano: NanoString;
}

export interface CustomerUsage {
  customer: string;
  points: CustomerUsagePoint[];
}

export interface EstimateRow {
  org_id?: string;
  evidence_id: string;
  reservation_id: string;
  attempt_no: number | null;
  evidence_class: "E2";
  kind: "client_estimate";
  amount_nano: NanoString;
  usage: Record<string, unknown>;
  source: string;
  observed_at: Iso;
  recorded_at?: Iso;
  actor?: string;
  reason?: string;
}

export interface BudgetVersionRow {
  node_id: string;
  version: number;
  name: string;
  parent_id: string | null;
  selector: Record<string, string>;
  limit_nano: NanoString;
  window_kind: string;
  window_tz: string;
  window_seconds: number | null;
  window_anchor: Iso | null;
  window_revision: number;
  strict: boolean;
  suspended: boolean;
  escrow: string;
  escrow_grant_nano: NanoString | null;
  escrow_exact_threshold_nano: NanoString | null;
  escrow_idle_seconds: number | null;
  valid_from: Iso;
  valid_to: Iso | null;
}

export interface BudgetHistory {
  versions: BudgetVersionRow[];
  configuration_history: AuditRow[];
}

export interface BulkCustomersResult {
  created: number;
  updated: number;
  total: number;
}

export interface CredentialRow {
  key_id: string;
  scopes: string[];
  created_at: Iso;
  expires_at: Iso | null;
  revoked_at: Iso | null;
  node_subtree: string | null;
}

export interface OrganizationRow {
  org_id: string;
  name: string;
  created_at: Iso;
  admission_paused: boolean;
  uncertain_settle_after_seconds: number;
}

export interface UnpricedRow {
  reservation_id: string;
  attempt_no: number;
  outcome_event_id: string | null;
  provider: string;
  usage: UsageRecord | null;
  unpriced_code: string;
}

export interface UsageInboxRow {
  kind: string;
  status?: string;
  priced?: { basis: string; status: string; provider: string; settled_nano?: NanoString; record?: PricingRecord };
  payload?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface UserRow {
  login: string;
  role: "admin" | "viewer";
  subtree: string | null;
  enabled: boolean;
  version: number;
}

export interface ProviderCapability {
  provider: string;
  api: string;
  /** Optional in the server contract; fall back to provider · api. */
  name?: string;
  kind: string;
  usage: string;
  streaming: string;
  pricing: string;
  upper_bound: string;
  strict_eligible: boolean;
  sdk: string | null;
  sdk_integration: string;
  retry: string;
  dimensions: string[];
  evidence: string[];
  limitations: string[];
  verified_on: string | null;
  base_url: string | null;
  protocol: string;
  doc: string | null;
  /** Usage counters the adapter reads but deliberately does not bill, to prevent double counting. */
  ignored_usage_counters: string[];
}

export interface Capabilities {
  role: string;
  providers: ProviderCapability[];
  failure_policies: string[];
  client_lease: boolean;
  metered_model: boolean;
  unavailable: string[];
  billing: string[];
}

export type FailurePolicy = Schemas["FailurePolicy"];
/** `lease.amount_nano` is a decimal string on read, a bigint on write. */
export interface FailureRuleRow {
  policy: FailurePolicy;
  acknowledge_unbounded_exposure?: boolean;
  lease?: { amount_nano: NanoString | number; ttl_seconds: number; max_percent?: number } | null;
}
export type ClientLeaseState = "HELD" | "UNCERTAIN" | "SETTLED_EXACT" | "SETTLED_RESOLVED" | "RELEASED" | "PARTIAL" | "PROVISIONAL" | string;
/** One row of `client_lease_status` (GET /v1/records/client-leases). */
export interface ClientLeaseRow {
  org_id?: string;
  lease_id: string;
  holder_instance_id: string;
  state: ClientLeaseState;
  amount_nano: NanoString;
  /** Moved from the lease to calls that reported use. */
  debited_nano: NanoString;
  /** Still held for this lease. */
  outstanding_nano: NanoString;
  /** Uncertain or provisional amount a lease left behind. */
  stranded_nano: NanoString;
  strict: boolean;
  ttl_seconds: number;
  renewals: number;
  created_at: Iso;
  renewed_at: Iso | null;
  expires_at: Iso;
  returned_at: Iso | null;
  tags: Record<string, string>;
  chain: ChainLink[];
}

export interface RecordRows {
  budgets: BudgetNodeRow;
  counters: CounterRow;
  requests: RequestRow;
  ledger: JournalRow;
  entries: PostingRow;
  attempts: AttemptRow;
  timeline: TransitionRow;
  health: HealthRow;
  jobs: JobRow;
  findings: Record<string, unknown>;
  holds: HoldRow;
  uncertain: UncertainRow;
  usage: UsageInboxRow;
  unpriced: UnpricedRow;
  audit: AuditRow;
  settings: AuditRow;
  alerts: AlertRow;
  deliveries: DeliveryRow;
  credentials: CredentialRow;
  organizations: OrganizationRow;
  leases: Record<string, unknown>;
  "client-leases": ClientLeaseRow;
  repairs: Record<string, unknown>;
  analytics: Record<string, unknown>;
  customers: CustomerRow;
  plans: PlanRow;
  "customer-nodes": Record<string, unknown>;
  estimates: EstimateRow;
  redrives: RedriveRow;
}
export type RecordResource = keyof RecordRows;

export interface Page<T> {
  items: T[];
  offset: number;
  more: boolean;
  next_cursor?: string | null;
}

export type SavedViewPage = "requests" | "analytics" | "budgets" | "customers" | "ledger" | "reconciliation" | "credentials" | "alerts" | "audit";
export interface SavedView {
  view_id: string;
  name: string;
  page: SavedViewPage;
  query: Record<string, string>;
  version: number;
  created_at: Iso;
  updated_at: Iso;
}
export interface SavedViewInput {
  name: string;
  page: SavedViewPage;
  query: Record<string, string>;
  version: number;
}
export interface ResourceSearchResult {
  kind: "request" | "customer" | "budget";
  identifier: string;
  label: string;
  detail: string | null;
}

export interface PageQuery {
  q?: string;
  limit?: number;
  offset?: number;
}

export interface RequestQuery {
  q?: string;
  from?: string;
  to?: string;
  state?: ReservationState[];
  provider?: string;
  model?: string;
  node?: string;
  project?: string;
  customer?: string;
  agent?: string;
  feature?: string;
  credential?: string;
  sort?: "created_at" | "charged_nano" | "bound_nano" | "provider" | "model_requested" | "state";
  order?: "asc" | "desc";
  cursor?: string;
  limit?: number;
  offset?: number;
}

// Write commands (bigint amounts serialize as JSON integer literals).
export interface ChangeInput {
  version: number;
  reason: string;
}

/** PUT /v1/alerts/{id}; version = current `alert_state` setting for the alert, else 0. */
export type AlertStateInput = ChangeInput & { state: "acknowledged" | "resolved" };
/** GET /v1/notifications/channels. Destinations are configured on the server; the browser only toggles them. */
export type Destination = Schemas["Destination"];
export type ChannelInput = ChangeInput & { enabled: boolean; target: string };
export type BudgetWindowKind = "day" | "week" | "month" | "lifetime" | "fixed";
export type WindowInput = ChangeInput & { window: BudgetWindowKind; timezone: string; seconds: number | null; anchor: Iso | null };
/** Two-phase: expected_nano null previews the re-priced amount; the same amount applies it. */
export type RecoveryInput = ChangeInput & { event: string; expected_nano: bigint | null };
export type BillingSource = "openai" | "anthropic" | "google_export" | "csv" | "bigquery" | "aws";
export type BillingPull = ChangeInput & { account: string; day: string; source: BillingSource; revision: string; exclusive: true; complete: true };
export type Job = Schemas["Job"];
export interface EscrowInput {
  grant_nano: bigint;
  exact_threshold_nano: bigint;
  idle_seconds: number;
}
export interface BudgetUpdate extends ChangeInput {
  limit_nano: bigint;
  suspended: boolean;
  escrow: EscrowInput | null;
}
export interface BudgetCreate {
  version: 0;
  reason: string;
  name: string;
  parent: string | null;
  selector: Record<string, string>;
  window: "day" | "week" | "month" | "lifetime" | "fixed";
  timezone: string;
  limit_nano: bigint;
  strict: boolean;
  seconds?: number | null;
  anchor?: string | null;
}
/** Alert threshold. The wire schema only accepts `fail_closed` here; the failure policy has its own command. */
export interface PolicyInput extends ChangeInput {
  threshold: number;
  failure: "fail_closed";
}
export interface LeaseTermsInput {
  amount_nano: bigint;
  ttl_seconds: number;
  max_percent?: number;
}
/** PUT /v1/manage/budgets/{node}/failure-policy */
export interface FailurePolicyInput extends ChangeInput {
  policy: FailurePolicy;
  /** Required for `fail_open`: there is no finite bound on what it can spend. */
  acknowledge_unbounded_exposure?: boolean;
  lease?: LeaseTermsInput | null;
}
export interface AccountInput extends ChangeInput {
  provider: string;
  external_id: string;
  timezone: string;
  delay_hours: number;
}
export interface CredentialInput extends ChangeInput {
  scopes: string[];
  subtree?: string | null;
  expires?: string | null;
  replaces?: string | null;
}
export interface PlanInput extends ChangeInput {
  name: string;
  timezone: string;
  day_limit_nano?: bigint | null;
  week_limit_nano?: bigint | null;
  month_limit_nano?: bigint | null;
  strict: boolean;
  parent?: string | null;
  failure?: { policy: FailurePolicy; acknowledge_unbounded_exposure?: boolean; lease?: LeaseTermsInput | null } | null;
}
export interface OverrideInput {
  day?: bigint;
  week?: bigint;
  month?: bigint;
}
export interface CustomerInput extends ChangeInput {
  plan?: string | null;
  timezone?: string | null;
  overrides?: OverrideInput;
  suspended?: boolean;
}
export interface CustomerSeedInput {
  external_id: string;
  plan?: string | null;
  timezone?: string | null;
  overrides?: OverrideInput;
  suspended?: boolean;
  version?: number;
}
export interface BulkCustomersInput extends ChangeInput {
  plan?: string | null;
  timezone?: string | null;
  suspended?: boolean;
  overrides?: OverrideInput;
  external_ids?: string[];
  items?: CustomerSeedInput[];
}
export interface EstimateInput extends ChangeInput {
  evidence_id?: string | null;
  amount_nano: bigint;
  usage?: Record<string, unknown>;
  source: string;
  attempt_no?: number | null;
  observed_at?: string | null;
}
export interface RedriveInput {
  channel: string;
  reason: string;
}
export interface InvoiceLine {
  source_id: string;
  nano: bigint;
  credit: boolean;
}
export interface InvoiceInput extends ChangeInput {
  account: string;
  day: string;
  revision: string;
  lines: InvoiceLine[];
  complete: boolean;
  exclusive: boolean;
  gross_without_discounts: boolean;
  epsilon_nano: bigint;
  resolve_zero: boolean;
  coverage_attestation: string;
}
export interface WriteOffInput extends ChangeInput {
  expected_uncertain: bigint;
  expected_provisional: bigint;
  confirm_reservation: string;
}
export interface UserInput {
  login: string;
  password?: string | null;
  role: "admin" | "viewer";
  subtree: string | null;
  enabled: boolean;
  version: number;
  reason: string;
}

export type ProposalOperation = "increase" | "reduce" | "pause" | "resume" | "threshold" | "set_limit";
export interface ActionInput {
  node: string;
  operation: ProposalOperation;
  percent: number;
  reason: string;
  limit_nano?: bigint;
}
export interface Proposal {
  id: string;
  actor: string;
  node: string;
  name: string;
  before: { limit_nano?: NanoString; suspended?: boolean; threshold?: number; [k: string]: unknown };
  after: { limit_nano?: NanoString; suspended?: boolean; threshold?: number; reason: string; [k: string]: unknown };
  version: number;
  expires: Iso;
}
export type ProposalState = "pending" | "approved" | "rejected" | "expired";
export interface ProposalDecision {
  state: ProposalState;
  proposal: Proposal;
}

// Agent investigation stream (POST /v1/agent/conversations/{id}, text/event-stream).
export type AgentTool =
  | "summary" | "compare" | "budget" | "provider" | "model" | "customer" | "project" | "retry"
  | "dimension" | "uncertain" | "forecast" | "simulate" | "invoice" | "threshold" | "budget_change"
  | "notifications" | "reconciliation" | "estimates";

export type AgentEvent =
  | { event: "started"; data: { turn: string } }
  | { event: "tool"; data: { tool: AgentTool; percent: number } }
  | { event: "result"; data: { tool: AgentTool; data: unknown } }
  | { event: "complete"; data: AgentSummary }
  | { event: "failed"; data: { turn?: string; detail: string } }
  | { event: "cancelled"; data: { turn: string } };

export interface AgentSummary {
  change_nano: NanoString;
  text: string;
  evidence: string;
  causality: "unverified" | string;
}

export interface ConversationTurn {
  turn: string;
  created: Iso;
  question: string;
  answer: { period: PeriodInput; results: { tool: AgentTool; data: unknown }[]; summary: AgentSummary } | null;
  cancelled: boolean;
}

export interface RealtimeEvent {
  event: "invalidate" | "revoked";
  resources: string[];
}
