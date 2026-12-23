import type * as T from "./types";

/**
 * Everything the console needs from a UsageGate server. `createHttpApi` binds it to the real
 * versioned API. `createDemoApi` (development demo builds only) binds it to a synthetic scenario.
 * Operations the server does not offer throw UnsupportedError; screens render that honestly.
 */
export interface UsageGateApi {
  readonly mode: "live" | "demo";

  // Session
  challenge(): Promise<string>;
  login(input: { organization: string; login: string; password: string }, csrf: string): Promise<T.Identity>;
  me(): Promise<T.Identity>;
  logout(): Promise<void>;
  changePassword(current: string, replacement: string): Promise<void>;
  sessions(): Promise<T.BrowserSession[]>;
  revokeSession(id: string): Promise<void>;
  users(): Promise<T.UserRow[]>;
  saveUser(input: T.UserInput): Promise<number>;
  setupAdministrator(input: { organization: string; login: string; password: string; bootstrapToken: string; organizationName?: string }): Promise<void>;

  // Discovery & health
  capabilities(): Promise<T.Capabilities>;
  ready(): Promise<boolean>;

  // Analytics
  overview(period: T.PeriodInput, signal?: AbortSignal): Promise<T.Overview>;
  spending(period: T.PeriodInput, signal?: AbortSignal): Promise<T.Report>;
  exportCsv(period: T.PeriodInput): Promise<Blob>;

  // Records
  records<R extends T.RecordResource>(
    resource: R,
    query?: T.PageQuery,
    signal?: AbortSignal,
  ): Promise<T.Page<T.RecordRows[R]>>;
  requests(query?: T.RequestQuery, signal?: AbortSignal): Promise<T.Page<T.RequestRow>>;
  exportRequests(query?: T.RequestQuery): Promise<Blob>;
  requestDetail(id: string, signal?: AbortSignal): Promise<T.RequestDetail>;
  searchResources(query: string, signal?: AbortSignal): Promise<T.ResourceSearchResult[]>;
  views(page: T.SavedViewPage, signal?: AbortSignal): Promise<T.SavedView[]>;
  saveView(id: string, input: T.SavedViewInput): Promise<T.SavedView>;
  deleteView(id: string, version: number): Promise<void>;

  // Management
  createBudget(node: string, input: T.BudgetCreate): Promise<number>;
  updateBudget(node: string, input: T.BudgetUpdate): Promise<number>;
  setPolicy(node: string, input: T.PolicyInput): Promise<number>;
  /** Failure policy of one budget (fail_closed, client_lease or acknowledged fail_open). */
  setFailurePolicy(node: string, input: T.FailurePolicyInput): Promise<number>;
  setAccount(account: string, input: T.AccountInput): Promise<number>;
  renameOrganization(input: T.ChangeInput & { name: string }): Promise<number>;
  createProject(id: string, input: { version: 0; reason: string; name: string; limit_nano: bigint; parent: string | null }): Promise<number>;
  issueCredential(input: T.CredentialInput): Promise<Record<string, string>>;
  revokeCredential(key: string, input: T.ChangeInput): Promise<void>;
  approveCatalog(digest: string, input: T.ChangeInput): Promise<number>;
  rejectCatalog(digest: string, input: T.ChangeInput): Promise<number>;
  archiveBudget(node: string, input: T.ChangeInput): Promise<number>;
  renameBudget(node: string, input: T.ChangeInput & { name: string }): Promise<number>;
  setBudgetWindow(node: string, input: T.WindowInput): Promise<number>;
  recoverPrice(reservation: string, input: T.RecoveryInput): Promise<bigint>;
  reconcile(invoice: T.InvoiceInput): Promise<Record<string, unknown>>;
  writeOff(reservation: string, input: T.WriteOffInput): Promise<number>;
  setAlertState(alert: string, input: T.AlertStateInput): Promise<number>;
  channels(): Promise<T.Destination[]>;
  setChannel(input: T.ChannelInput): Promise<number>;
  notificationDiagnostics(): Promise<T.NotificationDiagnostics>;
  notificationDeliveries(query?: { alert?: string; channel?: string; limit?: number }): Promise<T.DeliveryRow[]>;
  redriveAlert(alert: string, input: T.RedriveInput): Promise<{ redrive_id: string }>;
  savePlan(plan: string, input: T.PlanInput): Promise<number>;
  saveCustomer(externalId: string, input: T.CustomerInput): Promise<number>;
  bulkCustomers(input: T.BulkCustomersInput): Promise<T.BulkCustomersResult>;
  customerDetail(externalId: string): Promise<T.CustomerDetail>;
  customerUsage(externalId: string, query?: { start?: string; end?: string }): Promise<T.CustomerUsage>;
  budgetHistory(node: string): Promise<T.BudgetHistory>;
  recordEstimate(reservation: string, input: T.EstimateInput): Promise<string>;

  // Background jobs (202 + job id, then poll)
  syncPricing(): Promise<string>;
  importBilling(pull: T.BillingPull): Promise<string>;
  job(id: string, signal?: AbortSignal): Promise<T.Job>;

  // Agent
  ask(
    conversation: string,
    question: string,
    period: T.PeriodInput,
    signal: AbortSignal,
  ): AsyncGenerator<T.AgentEvent>;
  conversation(id: string): Promise<T.ConversationTurn[]>;
  cancelTurn(turn: string): Promise<void>;
  propose(input: T.ActionInput): Promise<T.Proposal>;
  proposal(id: string): Promise<T.ProposalDecision>;
  decide(id: string, decision: "approve" | "reject"): Promise<T.ProposalDecision>;

  // Realtime invalidation
  subscribe(handler: (event: T.RealtimeEvent) => void, status: (s: ConnectionStatus) => void): () => void;
}

export type ConnectionStatus = "connecting" | "open" | "reconnecting" | "closed";
