// Development demo binding of UsageGateApi. Loaded only when the app is built with
// `--mode demo` (`__DEMO__`), never as a fallback for a failing live server.

import type { UsageGateApi } from "@/api/client";
import { ApiError } from "@/api/errors";
import type * as T from "@/api/types";
import { MODELS, catalogSnapshot } from "./catalog";
import { planFor } from "./planner";
import { demoId, mulberry32 } from "./rng";
import {
  DAY_MS,
  HELIOS,
  NORTHWIND,
  buildWorld,
  chainFor,
  costOf,
  indexOfRequest,
  requestId,
  stateName,
  type World,
} from "./world";

const CANDIDATE = "sha256:demo-candidate-7d1e";

const ACCOUNTS = { budget_spend: "0b6a1d3e-0000-4000-8000-00000000a001", provider_payable: "0b6a1d3e-0000-4000-8000-00000000a002", provisional_charge: "0b6a1d3e-0000-4000-8000-00000000a003", writeoff: "0b6a1d3e-0000-4000-8000-00000000a004", uncertain_clearing: "0b6a1d3e-0000-4000-8000-00000000a005", unattributed: "0b6a1d3e-0000-4000-8000-00000000a006" } as const;

const sleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const t = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(t);
      reject(new ApiError("aborted", "Request cancelled"));
    });
  });

interface Mutable {
  audit: T.AuditRow[];
  proposals: Map<string, { proposal: T.Proposal; state: T.ProposalState }>;
  policies: Map<string, number>;
  /** Policies that predate the retained audit history (rendered as version 1). */
  seedPolicies: Map<string, number>;
  conversations: Map<string, T.ConversationTurn[]>;
  users: T.UserRow[];
  sessions: T.BrowserSession[];
  writtenOff: Set<number>;
  activeCatalog: string;
  jobs: Map<string, T.Job>;
  plans: T.PlanRow[];
  customers: T.CustomerRow[];
  estimates: T.EstimateRow[];
  redrives: T.RedriveRow[];
  views: T.SavedView[];
  /** Failure policy per budget; absent means fail_closed. */
  failures: Map<string, DemoFailure>;
}

interface DemoFailure {
  policy: T.FailurePolicy;
  ack: boolean;
  lease: { amount: bigint; ttl: number; percent: number } | null;
}

/** The same columns the server's budget_nodes view returns after ADR-0023. */
function failureColumns(m: Mutable, node: string): Pick<T.BudgetNodeRow, "failure_policy" | "fail_open_acknowledged" | "client_lease_amount_nano" | "client_lease_ttl_seconds" | "client_lease_max_percent"> {
  const f = m.failures.get(node);
  return {
    failure_policy: f?.policy ?? "fail_closed",
    fail_open_acknowledged: f?.ack ?? false,
    client_lease_amount_nano: f?.lease ? f.lease.amount.toString() : null,
    client_lease_ttl_seconds: f?.lease?.ttl ?? null,
    client_lease_max_percent: f?.lease?.percent ?? null,
  };
}

export function createDemoApi(): UsageGateApi {
  const worlds = new Map<string, World>();
  const states = new Map<string, Mutable>();
  let orgId = NORTHWIND.id;
  let signedIn = false;
  const now = new Date();

  const world = (): World => {
    let w = worlds.get(orgId);
    if (!w) {
      w = buildWorld(orgId === HELIOS.id ? HELIOS : NORTHWIND, now);
      worlds.set(orgId, w);
    }
    return w;
  };
  const mutable = (): Mutable => {
    let m = states.get(orgId);
    if (!m) {
      m = seedMutable(world());
      states.set(orgId, m);
    }
    return m;
  };

  const identity = (): T.Identity => ({
    organization: orgId,
    login: "ops@northwind.example",
    csrf: "demo-csrf",
    role: "admin",
    subtree: null,
    session: "00000000-0000-4000-8000-0000000000d0",
  });

  const latency = () => sleep(120 + Math.random() * 180);

  function requireSession() {
    if (!signedIn) throw new ApiError("unauthenticated", "Login required", 401);
  }

  const api: UsageGateApi = {
    mode: "demo",

    async challenge() {
      return "demo-challenge";
    },
    async login(input) {
      await latency();
      if (input.password.length < 4) throw new ApiError("unauthenticated", "Invalid credentials", 401);
      orgId = input.organization === HELIOS.id ? HELIOS.id : NORTHWIND.id;
      signedIn = true;
      return identity();
    },
    async me() {
      // The demo starts signed in so the journey begins on the overview.
      signedIn = true;
      return identity();
    },
    async logout() {
      signedIn = false;
    },
    async changePassword(current, replacement) {
      await latency();
      if (current === replacement) throw new ApiError("validation", "Choose a different password", 422);
    },
    async sessions() {
      requireSession();
      return mutable().sessions;
    },
    async revokeSession(id) {
      const m = mutable();
      m.sessions = m.sessions.filter((s) => s.public_id !== id);
    },
    async users() {
      return mutable().users;
    },
    async saveUser(input) {
      await latency();
      const m = mutable();
      const existing = m.users.find((u) => u.login === input.login);
      if (existing && existing.version !== input.version) throw new ApiError("conflict", "Conflicting change", 409);
      const next: T.UserRow = { login: input.login, role: input.role, subtree: input.subtree, enabled: input.enabled, version: (existing?.version ?? -1) + 1 };
      m.users = existing ? m.users.map((u) => (u.login === input.login ? next : u)) : [...m.users, next];
      audit("user", input.login, input.reason, { role: input.role, enabled: input.enabled });
      return next.version;
    },
    async setupAdministrator(input) {
      await latency();
      if (!input.bootstrapToken.trim()) throw new ApiError("unauthenticated", "Bootstrap token required", 403);
    },

    async capabilities() {
      return demoCapabilities();
    },
    async ready() {
      return true;
    },

    async overview(period, signal) {
      requireSession();
      await sleep(140, signal);
      const w = world();
      const prior = { ...period, start: new Date(2 * Date.parse(period.start) - Date.parse(period.end)).toISOString(), end: period.start };
      return {
        as_of: new Date().toISOString(),
        current: totals(w, period),
        previous: totals(w, prior),
        capacity: period.node ? capacity(w, period.node) : null,
      };
    },
    async spending(period, signal) {
      requireSession();
      await sleep(160, signal);
      return grouped(world(), period);
    },
    async exportCsv(period) {
      const report = grouped(world(), period);
      const lines = ["group,confirmed_nano,provisional_nano,units", ...report.points.map((p) => `${p.label ?? ""},${p.confirmed_nano ?? ""},${p.provisional_nano ?? ""},${p.units ?? ""}`)];
      return new Blob([lines.join("\n")], { type: "text/csv" });
    },

    async requests(query = {}, signal) {
      requireSession();
      await sleep(110, signal);
      return searchRequests(world(), query) as never;
    },
    async records(resource, query = {}, signal) {
      requireSession();
      await sleep(110, signal);
      return records(world(), mutable(), resource, query) as never;
    },
    async requestDetail(id, signal) {
      await sleep(130, signal);
      const w = world();
      const i = indexOfRequest(w, id);
      if (i < 0) throw new ApiError("not_found", "Unknown request", 404);
      // Retention is modelled for finished requests older than 80 days: moved, not deleted (ADR-0024).
      const archived = Date.now() - w.cols.at[i]! > 80 * DAY_MS && w.cols.state[i] !== 5;
      const d = detail(w, i);
      return archived ? { ...d, archived_at: new Date(w.cols.at[i]! + 76 * DAY_MS).toISOString() } : d;
    },
    async exportRequests(query = {}) {
      requireSession();
      const page = searchRequests(world(), { ...query, limit: 10_000, offset: 0, cursor: undefined });
      const columns = ["reservation_id", "logical_call_id", "created_at", "state", "provider", "model_requested", "project", "customer", "bound_nano", "charged_nano", "uncertain_nano", "provisional_nano", "denied_node", "denied_reason"];
      const escape = (value: unknown) => `"${String(value ?? "").replaceAll('"', '""')}"`;
      const lines = page.items.map((row) => columns.map((key) => escape(key === "project" || key === "customer" ? row.tags[key] : row[key as keyof T.RequestRow])).join(","));
      return new Blob([[columns.join(","), ...lines].join("\n")], { type: "text/csv" });
    },
    async searchResources(query, signal) {
      requireSession();
      await sleep(80, signal);
      const w = world();
      const needle = query.toLowerCase();
      const budgets: T.ResourceSearchResult[] = w.nodes.filter((n) => n.name.toLowerCase().startsWith(needle) || n.node_id === query).slice(0, 12).map((n) => ({ kind: "budget", identifier: n.node_id, label: n.name, detail: "Budget node" }));
      const customers: T.ResourceSearchResult[] = mutable().customers.filter((c) => c.external_id.toLowerCase().startsWith(needle)).slice(0, 12).map((c) => ({ kind: "customer", identifier: c.external_id, label: c.external_id, detail: `${c.plan_id} · ${c.status}` }));
      const requests: T.ResourceSearchResult[] = [];
      for (let i = w.cols.n - 1; i >= 0 && requests.length < 12; i--) {
        const id = requestId(w, i);
        if (id === query) { const row = requestRow(w, i); requests.push({ kind: "request", identifier: id, label: row.logical_call_id ?? id, detail: `${row.provider} · ${row.model_requested}` }); }
      }
      return [...budgets, ...customers, ...requests].slice(0, 12);
    },
    async views(page, signal) {
      requireSession();
      await sleep(60, signal);
      return mutable().views.filter((v) => v.page === page);
    },
    async saveView(id, input) {
      requireSession();
      await latency();
      const m = mutable();
      const existing = m.views.find((v) => v.view_id === id);
      if ((existing?.version ?? 0) !== input.version) throw new ApiError("conflict", "Saved view changed or does not exist", 409);
      const now = new Date().toISOString();
      const view: T.SavedView = { view_id: id, name: input.name.trim(), page: input.page, query: input.query, version: input.version + 1, created_at: existing?.created_at ?? now, updated_at: now };
      m.views = existing ? m.views.map((v) => v.view_id === id ? view : v) : [view, ...m.views];
      return view;
    },
    async deleteView(id, version) {
      requireSession();
      await latency();
      const m = mutable();
      const existing = m.views.find((v) => v.view_id === id);
      if (!existing || existing.version !== version) throw new ApiError("conflict", "Saved view changed or does not exist", 409);
      m.views = m.views.filter((v) => v.view_id !== id);
    },

    async createBudget(node, input) {
      await latency();
      const w = world();
      w.nodes.push({
        node_id: node, parent_id: input.parent, name: input.name, selector: input.selector,
        window_kind: input.window === "lifetime" ? "lifetime" : input.window === "day" ? "day" : "month",
        limit_nano: input.limit_nano, strict: input.strict, suspended: false, version: 1, escrow: "off",
        valid_from: new Date().toISOString(), project: input.selector.project ?? null, perCustomer: input.selector.customer === "*",
      });
      audit("budget", node, input.reason, { name: input.name, limit_nano: input.limit_nano.toString(), parent: input.parent });
      return 1;
    },
    async updateBudget(node, input) {
      await latency();
      return applyBudget(node, input);
    },
    async setPolicy(node, input) {
      await latency();
      const m = mutable();
      if (settingVersion(world(), m, "Policy", node) !== input.version) throw new ApiError("conflict", "Stale version", 409);
      audit("Policy", node, input.reason, { threshold: input.threshold, failure: input.failure, version: input.version }, m.policies.has(node) ? { threshold: m.policies.get(node) } : null);
      m.policies.set(node, input.threshold);
      return input.version + 1;
    },
    async setFailurePolicy(node, input) {
      await latency();
      const w = world();
      const m = mutable();
      const n = w.nodes.find((x) => x.node_id === node);
      if (!n || n.version !== input.version) throw new ApiError("conflict", "Unknown node or stale version", 409);
      const bad = (message: string) => new ApiError("validation", message, 422);
      const lease = input.lease ?? null;
      if ((input.policy === "client_lease") !== (lease !== null)) throw bad("invalid failure policy");
      if (lease && (lease.amount_nano < 1n || lease.amount_nano > 10n ** 18n || lease.ttl_seconds < 30 || lease.ttl_seconds > 86_400 || (lease.max_percent ?? 50) < 1 || (lease.max_percent ?? 50) > 100)) throw bad("invalid failure policy");
      if (input.policy === "fail_open") {
        if (!input.acknowledge_unbounded_exposure) throw bad("fail_open has no finite exposure bound: acknowledge_unbounded_exposure is required");
        if (n.strict) throw bad("a strict budget cannot fail open");
        for (let up = n.parent_id ? w.nodes.find((x) => x.node_id === n.parent_id) : undefined; up; up = up.parent_id ? w.nodes.find((x) => x.node_id === up!.parent_id) : undefined) {
          if (up.strict || (m.failures.get(up.node_id)?.policy ?? "fail_closed") === "fail_closed") throw bad("fail_open is not allowed below a strict or fail_closed budget");
        }
      }
      const previous = failureColumns(m, node);
      m.failures.set(node, { policy: input.policy, ack: input.policy === "fail_open", lease: lease ? { amount: lease.amount_nano, ttl: lease.ttl_seconds, percent: lease.max_percent ?? 50 } : null });
      n.version += 1;
      audit("budget", node, input.reason, { policy: input.policy, acknowledge_unbounded_exposure: input.policy === "fail_open", version: n.version, ...(lease ? { client_lease_amount_nano: lease.amount_nano.toString(), client_lease_ttl_seconds: lease.ttl_seconds } : {}) }, previous as unknown as Record<string, unknown>);
      return n.version;
    },
    async setAccount(account, input) {
      await latency();
      if (settingVersion(world(), mutable(), "Account", account) !== input.version) throw new ApiError("conflict", "Stale version", 409);
      audit("Account", account, input.reason, { provider: input.provider, external_id: input.external_id, timezone: input.timezone, delay_hours: input.delay_hours });
      return input.version + 1;
    },
    async renameOrganization(input) {
      await latency();
      world().spec.name = input.name;
      audit("organization", orgId, input.reason, { name: input.name });
      return input.version + 1;
    },
    async createProject(id, input) {
      await latency();
      const w = world();
      w.nodes.push({ node_id: id, parent_id: input.parent ?? w.nodes[0]!.node_id, name: input.name, selector: { project: id }, window_kind: "month", limit_nano: input.limit_nano, strict: false, suspended: false, version: 1, escrow: "off", valid_from: new Date().toISOString(), project: input.name, perCustomer: false });
      audit("budget", id, input.reason, { name: input.name, limit_nano: input.limit_nano.toString() });
      return 1;
    },
    async issueCredential(input) {
      await latency();
      const rand = mulberry32(Date.now() & 0xffff);
      const keyId = Array.from({ length: 16 }, () => Math.floor(rand() * 16).toString(16)).join("");
      const secret = Array.from({ length: 40 }, () => "abcdefghijkmnpqrstuvwxyz23456789"[Math.floor(rand() * 32)]).join("");
      world().keys.unshift({ key_id: keyId, scopes: input.scopes, created_at: new Date().toISOString(), expires_at: input.expires ?? null, revoked_at: null, node_subtree: input.subtree ?? null, label: input.reason });
      if (input.replaces) {
        const old = world().keys.find((k) => k.key_id === input.replaces);
        if (old) old.revoked_at = new Date().toISOString();
      }
      audit("credential", keyId, input.reason, { scopes: input.scopes, replaces: input.replaces ?? null });
      return { key_id: keyId, token: `ugk_demo_${keyId}_${secret}` };
    },
    async revokeCredential(key, input) {
      await latency();
      const k = world().keys.find((x) => x.key_id === key);
      if (!k) throw new ApiError("not_found", "Unknown credential", 404);
      if (k.revoked_at) throw new ApiError("conflict", "Already revoked", 409);
      k.revoked_at = new Date().toISOString();
      audit("credential", key, input.reason, { revoked: true });
    },
    async approveCatalog(digest, input) {
      await latency();
      const m = mutable();
      if (m.activeCatalog === digest) throw new ApiError("conflict", "Catalog already active", 409);
      if (settingVersion(world(), m, "rejected", digest) > 0) throw new ApiError("conflict", "Rejected snapshot", 409);
      m.activeCatalog = digest;
      audit("active", "organization", input.reason, { fingerprint: digest });
      return input.version + 1;
    },
    async reconcile(invoice) {
      await latency();
      const reported = invoice.lines.reduce((s, l) => s + (l.credit ? -l.nano : l.nano), 0n);
      const w = world();
      const acct = currentSettings(w, mutable()).find((r) => r.resource === "Account" && r.target === invoice.account);
      if (!acct) throw new ApiError("not_found", "Unknown billing account", 404);
      const provider = String(acct.configuration.provider);
      if (settingVersion(w, mutable(), "reconciliation", `${provider}/${invoice.day}`) !== invoice.version) throw new ApiError("conflict", "Stale version", 409);
      const certain = providerDay(w, provider, Date.parse(invoice.day + "T00:00:00Z"));
      const delta = reported - certain;
      const config = reconciliationConfig(provider, invoice.day, certain, delta, invoice.revision, invoice.complete, invoice.exclusive);
      audit("reconciliation", `${provider}/${invoice.day}`, invoice.reason, config);
      return config;
    },
    async writeOff(reservation, input) {
      await latency();
      const w = world();
      const i = indexOfRequest(w, reservation);
      if (i < 0) throw new ApiError("not_found", "Unknown request", 404);
      if (input.confirm_reservation !== reservation) throw new ApiError("validation", "Confirmation does not match", 422);
      if (BigInt(w.cols.uncertain[i]!) !== input.expected_uncertain || BigInt(w.cols.provisional[i]!) !== input.expected_provisional) {
        throw new ApiError("conflict", "Amounts changed since you loaded this charge. Reload and review again.", 409);
      }
      w.cols.state[i] = 6; // SETTLED_RESOLVED
      w.cols.uncertain[i] = 0n;
      w.cols.provisional[i] = 0n;
      mutable().writtenOff.add(i);
      audit("writeoff", reservation, input.reason, { expected_uncertain: input.expected_uncertain.toString(), expected_provisional: input.expected_provisional.toString() });
      return 1;
    },
    async setAlertState(alert, input) {
      await latency();
      const m = mutable();
      if (settingVersion(world(), m, "alert_state", alert) !== input.version) throw new ApiError("conflict", "Stale version", 409);
      audit("alert_state", alert, input.reason, { state: input.state, version: input.version });
      return input.version + 1;
    },
    async channels() {
      await latency();
      return currentSettings(world(), mutable())
        .filter((r) => r.resource === "channel")
        .map((r) => ({ target: r.target, enabled: Boolean(r.configuration.enabled), version: r.version }));
    },
    async setChannel(input) {
      await latency();
      if (!/^[a-zA-Z0-9_-]{1,64}$/.test(input.target)) throw new ApiError("validation", "Some fields are invalid", 422, undefined, [{ path: "target", message: "Use letters, digits, - or _" }]);
      if (settingVersion(world(), mutable(), "channel", input.target) !== input.version) throw new ApiError("conflict", "Stale version", 409);
      audit("channel", input.target, input.reason, { enabled: input.enabled, target: input.target, version: input.version });
      return input.version + 1;
    },
    async notificationDiagnostics() {
      await latency();
      return notificationDiagnostics(world(), mutable());
    },
    async notificationDeliveries(query = {}) {
      await latency();
      return deliveryRows(world(), mutable())
        .filter((r) => (!query.alert || r.alert_id === query.alert) && (!query.channel || r.channel === query.channel))
        .slice(0, query.limit ?? 100);
    },
    async redriveAlert(alert, input) {
      await latency();
      const m = mutable();
      const alerts = alertRows(world(), m);
      if (!alerts.some((a) => a.alert_id === alert)) throw new ApiError("not_found", "Unknown alert", 404);
      const failed = deliveryRows(world(), m).find((d) => d.alert_id === alert && d.channel === input.channel);
      if (!failed) throw new ApiError("conflict", "No failed delivery for this channel", 409);
      if (failed.sent) throw new ApiError("conflict", "Delivery already succeeded", 409);
      const id = demoId(45, m.redrives.length + 1);
      m.redrives.unshift({ redrive_id: id, alert_id: alert, channel: input.channel, requested_at: new Date().toISOString(), consumed_at: null, actor: "user:ops@northwind.example", reason: input.reason });
      audit("redrive", id, input.reason, { alert, channel: input.channel });
      return { redrive_id: id };
    },
    async savePlan(plan, input) {
      await latency();
      const m = mutable();
      const rows = m.plans.filter((x) => x.plan_id === plan);
      const current = rows.find((x) => !x.valid_to);
      if (input.version === 0 && current) throw new ApiError("conflict", "Plan already exists", 409);
      if (input.version > 0 && (!current || current.version !== input.version)) throw new ApiError("conflict", "Stale plan", 409);
      const version = input.version + 1;
      const now = new Date().toISOString();
      if (current) current.valid_to = now;
      m.plans.unshift({
        org_id: orgId, plan_id: plan, version, name: input.name, timezone: input.timezone,
        day_limit_nano: input.day_limit_nano != null ? input.day_limit_nano.toString() : null,
        week_limit_nano: input.week_limit_nano != null ? input.week_limit_nano.toString() : null,
        month_limit_nano: input.month_limit_nano != null ? input.month_limit_nano.toString() : null,
        strict: input.strict, parent_id: input.parent ?? null, valid_from: now, valid_to: null,
        failure: input.failure ? { policy: input.failure.policy, acknowledge_unbounded_exposure: input.failure.acknowledge_unbounded_exposure ?? false, lease: input.failure.lease ? { amount_nano: input.failure.lease.amount_nano.toString(), ttl_seconds: input.failure.lease.ttl_seconds, max_percent: input.failure.lease.max_percent ?? 50 } : null } : { policy: "fail_closed" },
      });
      audit("plan", plan, input.reason, { name: input.name, version });
      return version;
    },
    async saveCustomer(externalId, input) {
      await latency();
      const m = mutable();
      const existing = m.customers.find((c) => c.external_id === externalId);
      if (input.version === 0 && existing) throw new ApiError("conflict", "Customer already exists", 409);
      if (input.version > 0 && (!existing || existing.version !== input.version)) throw new ApiError("conflict", "Stale customer", 409);
      const planId = input.plan ?? existing?.plan_id;
      if (!planId || !m.plans.some((p) => p.plan_id === planId && !p.valid_to)) throw new ApiError("validation", "Unknown plan", 422);
      const overrides = Object.fromEntries(Object.entries(input.overrides ?? {}).filter(([, v]) => v !== undefined).map(([k, v]) => [k, v!.toString()]));
      const now = new Date().toISOString();
      const row: T.CustomerRow = existing
        ? { ...existing, plan_id: planId, status: input.suspended ? "suspended" : "active", timezone: input.timezone ?? null, overrides, version: existing.version + 1, updated_at: now }
        : { org_id: orgId, customer_id: demoId(44, m.customers.length + 1), external_id: externalId, plan_id: planId, version: 1, status: input.suspended ? "suspended" : "active", timezone: input.timezone ?? null, overrides, created_at: now, updated_at: now };
      m.customers = existing ? m.customers.map((c) => (c.external_id === externalId ? row : c)) : [...m.customers, row];
      audit("customer", externalId, input.reason, { plan_id: planId, status: row.status, overrides, version: row.version });
      return row.version;
    },
    async bulkCustomers(input) {
      await latency();
      const m = mutable();
      const create = (externalId: string, planId: string | null | undefined, timezone: string | null | undefined, suspended: boolean, overrides: T.OverrideInput | undefined) => {
        const existing = m.customers.find((c) => c.external_id === externalId);
        if (existing) return false;
        const chosen = planId ?? input.plan ?? m.plans.find((p) => !p.valid_to)?.plan_id;
        if (!chosen || !m.plans.some((p) => p.plan_id === chosen && !p.valid_to)) throw new ApiError("validation", "Unknown plan", 422);
        const now = new Date().toISOString();
        m.customers.push({ org_id: orgId, customer_id: demoId(44, m.customers.length + 1), external_id: externalId, plan_id: chosen, version: 1, status: suspended ? "suspended" : "active", timezone: timezone ?? input.timezone ?? null, overrides: Object.fromEntries(Object.entries(overrides ?? input.overrides ?? {}).filter(([, v]) => v !== undefined).map(([k, v]) => [k, v!.toString()])), created_at: now, updated_at: now });
        return true;
      };
      let created = 0;
      let updated = 0;
      if (input.external_ids?.length) {
        for (const ext of input.external_ids) if (create(ext, input.plan, input.timezone, Boolean(input.suspended), input.overrides)) created++;
      } else {
        for (const item of input.items ?? []) {
          if ((item.version ?? 0) === 0) {
            if (create(item.external_id, item.plan, item.timezone, Boolean(item.suspended), item.overrides)) created++;
          } else {
            await api.saveCustomer(item.external_id, { version: item.version!, reason: input.reason, plan: item.plan, timezone: item.timezone, overrides: item.overrides, suspended: item.suspended });
            updated++;
          }
        }
      }
      audit("customer-bulk", demoId(46, m.audit.length + 1), input.reason, { created, updated });
      return { created, updated, total: created + updated };
    },
    async customerDetail(externalId) {
      await latency();
      const w = world();
      const m = mutable();
      const c = m.customers.find((x) => x.external_id === externalId);
      if (!c) throw new ApiError("not_found", "Unknown customer", 404);
      const plan = m.plans.find((p) => p.plan_id === c.plan_id && !p.valid_to) ?? null;
      const limits: Record<"day" | "week" | "month", bigint | null> = {
        day: c.overrides.day !== undefined ? BigInt(c.overrides.day) : plan?.day_limit_nano ? BigInt(plan.day_limit_nano) : null,
        week: c.overrides.week !== undefined ? BigInt(c.overrides.week) : plan?.week_limit_nano ? BigInt(plan.week_limit_nano) : null,
        month: c.overrides.month !== undefined ? BigInt(c.overrides.month) : plan?.month_limit_nano ? BigInt(plan.month_limit_nano) : null,
      };
      const now = Date.now();
      const windows: Record<"day" | "week" | "month", number> = { day: Math.floor(now / DAY_MS) * DAY_MS, week: Math.floor(now / DAY_MS) * DAY_MS - ((new Date(now).getUTCDay() + 6) % 7) * DAY_MS, month: w.monthStart };
      const nodes: T.CustomerNodeRow[] = (["day", "week", "month"] as const).filter((k) => limits[k] !== null).map((k, i) => {
        const limit = limits[k]!;
        let spent = 0n, held = 0n, uncertain = 0n, provisional = 0n;
        for (const idx of matching(w, { start: windows[k], end: Infinity, node: null, provider: null, model: null, tag: "customer", value: externalId })) {
          spent += w.cols.charged[idx]!; uncertain += w.cols.uncertain[idx]!; provisional += w.cols.provisional[idx]!;
          if (stateName(w.cols.state[idx]!) === "HELD") held += w.cols.bound[idx]!;
        }
        return {
          window_kind: k, node_id: demoId(42, m.customers.findIndex((x) => x.external_id === externalId) * 3 + i), version: 1,
          name: `customer:${externalId}:${k}`, limit_nano: limit.toString(), node_window: k, window_tz: c.timezone ?? plan?.timezone ?? "UTC",
          strict: plan?.strict ?? false, suspended: c.status === "suspended", valid_from: c.created_at,
          counters: [{ node_id: "", scope_key: "", window_id: `${k}:${new Date(windows[k]).toISOString().slice(0, 10)}`, window_start: new Date(windows[k]).toISOString(), window_end: new Date(windows[k] + (k === "day" ? DAY_MS : k === "week" ? 7 * DAY_MS : 30 * DAY_MS)).toISOString(), limit_nano: limit.toString(), held_nano: held.toString(), spent_nano: spent.toString(), uncertain_nano: uncertain.toString(), provisional_nano: provisional.toString(), escrow_nano: "0", escrow_on: false, suspended: c.status === "suspended", config_version: 1 }],
        };
      });
      const history: T.CustomerHistoryRow[] = m.audit.filter((a) => a.resource === "customer" && a.target === externalId).map((a) => ({ version: a.version, actor: a.actor, reason: a.reason, changed_at: a.changed_at, previous: a.previous, configuration: a.configuration }));
      return { customer: c, plan, nodes, history };
    },
    async customerUsage(externalId, query = {}) {
      await latency();
      const w = world();
      const start = query.start ? Date.parse(query.start) : 0;
      const end = query.end ? Date.parse(query.end) : Infinity;
      const rows = new Map<string, T.CustomerUsagePoint>();
      for (const i of matching(w, { start, end, node: null, provider: null, model: null, tag: "customer", value: externalId })) {
        const m = MODELS[w.cols.model[i]!]!;
        const day = new Date(w.cols.at[i]!).toISOString().slice(0, 10);
        const key = `${day}|${m.provider}|${m.model}`;
        const row = rows.get(key) ?? { bucket_day: day, provider: m.provider, model: m.model, requests: 0, confirmed_nano: "0", provisional_nano: "0", uncertain_nano: "0", held_nano: "0" };
        row.requests++;
        row.confirmed_nano = (BigInt(row.confirmed_nano) + w.cols.charged[i]!).toString();
        row.provisional_nano = (BigInt(row.provisional_nano) + w.cols.provisional[i]!).toString();
        row.uncertain_nano = (BigInt(row.uncertain_nano) + w.cols.uncertain[i]!).toString();
        if (stateName(w.cols.state[i]!) === "HELD") row.held_nano = (BigInt(row.held_nano) + w.cols.bound[i]!).toString();
        rows.set(key, row);
      }
      return { customer: externalId, points: [...rows.values()].sort((a, b) => b.bucket_day.localeCompare(a.bucket_day) || b.requests - a.requests).slice(0, 500) };
    },
    async budgetHistory(node) {
      await latency();
      const w = world();
      const n = w.nodes.find((x) => x.node_id === node);
      if (!n) throw new ApiError("not_found", "Unknown node", 404);
      return {
        versions: [{ node_id: n.node_id, version: n.version, name: n.name, parent_id: n.parent_id, selector: n.selector, limit_nano: n.limit_nano.toString(), window_kind: n.window_kind, window_tz: "UTC", window_seconds: null, window_anchor: null, window_revision: 0, strict: n.strict, suspended: n.suspended, escrow: n.escrow, escrow_grant_nano: n.escrow === "on" ? "5000000000" : null, escrow_exact_threshold_nano: n.escrow === "on" ? "50000000000" : null, escrow_idle_seconds: n.escrow === "on" ? 30 : null, ...failureColumns(mutable(), n.node_id), valid_from: n.valid_from, valid_to: null }],
        configuration_history: mutable().audit.filter((a) => (a.resource === "budget" || a.resource === "archive") && (a.target === node || a.target.startsWith(`${node}/`))),
      };
    },
    async recordEstimate(reservation, input) {
      await latency();
      const w = world();
      const m = mutable();
      if (indexOfRequest(w, reservation) < 0) throw new ApiError("not_found", "Unknown reservation", 404);
      const id = input.evidence_id ?? demoId(47, m.estimates.length + 1);
      const existing = m.estimates.find((e) => e.evidence_id === id);
      if (existing) {
        if (existing.reservation_id !== reservation || existing.amount_nano !== input.amount_nano.toString() || existing.source !== input.source) throw new ApiError("conflict", "Conflicting client evidence identifier", 409);
        return id;
      }
      const now = new Date().toISOString();
      m.estimates.unshift({ org_id: orgId, evidence_id: id, reservation_id: reservation, attempt_no: input.attempt_no ?? null, evidence_class: "E2", kind: "client_estimate", amount_nano: input.amount_nano.toString(), usage: input.usage ?? {}, source: input.source, observed_at: input.observed_at ?? now, recorded_at: now, actor: "user:ops@northwind.example", reason: input.reason });
      audit("estimate", id, input.reason, { reservation_id: reservation, amount_nano: input.amount_nano.toString(), evidence_class: "E2" });
      return id;
    },
    async rejectCatalog(digest, input) {
      await latency();
      const m = mutable();
      if (m.activeCatalog === digest) throw new ApiError("conflict", "Roll back before rejecting an active snapshot", 409);
      if (digest !== CANDIDATE) throw new ApiError("not_found", "Unknown candidate", 404);
      if (settingVersion(world(), m, "rejected", digest) !== input.version) throw new ApiError("conflict", "Stale version", 409);
      audit("rejected", digest, input.reason, { version: input.version });
      return input.version + 1;
    },
    async archiveBudget(node, input) {
      await latency();
      const n = world().nodes.find((x) => x.node_id === node);
      if (!n || n.version !== input.version) throw new ApiError("conflict", "Unknown node or stale version", 409);
      const version = applyBudget(node, { version: input.version, reason: input.reason, limit_nano: n.limit_nano, suspended: true, escrow: null });
      audit("archive", `${node}/${version}`, input.reason, { node, version });
      return version;
    },
    async renameBudget(node, input) {
      await latency();
      const n = world().nodes.find((x) => x.node_id === node);
      if (!n || n.version !== input.version) throw new ApiError("conflict", "Unknown node or stale version", 409);
      audit("budget", node, input.reason, { name: input.name, version: n.version + 1 }, { name: n.name });
      n.name = input.name;
      n.version += 1;
      return n.version;
    },
    async setBudgetWindow(node, input) {
      await latency();
      const w = world();
      const n = w.nodes.find((x) => x.node_id === node);
      if (!n || n.version !== input.version) throw new ApiError("conflict", "Unknown node or stale version", 409);
      if ((input.window === "fixed") !== (input.seconds !== null) || (input.window === "fixed") !== (input.anchor !== null)) throw new ApiError("validation", "Only fixed windows require both seconds and anchor", 422);
      audit("budget", node, input.reason, { window: input.window, timezone: input.timezone, version: n.version + 1 }, { window: n.window_kind });
      n.window_kind = input.window as typeof n.window_kind;
      n.version += 1;
      return n.version;
    },
    async recoverPrice(reservation, input) {
      await latency();
      const w = world();
      const m = mutable();
      const i = indexOfRequest(w, reservation);
      if (i < 0 || w.cols.state[i] !== 5) throw new ApiError("not_found", "Unknown unpriced attempt", 404);
      // The demo's unpriced usage references a model that only the pending catalog candidate prices.
      if (m.activeCatalog !== CANDIDATE) throw new ApiError("conflict", "Still missing a price", 409);
      const c = w.cols;
      const price = costOf(c.model[i]!, c.input[i]!, c.cached[i]!, c.output[i]!, c.reasoning[i]!, c.at[i]!, w.now.getTime());
      if (input.expected_nano === null) return price;
      if (price !== input.expected_nano) throw new ApiError("conflict", "Missing price or changed estimate", 409);
      if (settingVersion(w, m, "recovery", input.event) !== input.version) throw new ApiError("conflict", "Stale version", 409);
      c.state[i] = 0;
      c.charged[i] = price;
      audit("recovery", input.event, input.reason, { reservation, settled_nano: price.toString() });
      return price;
    },
    async syncPricing() {
      await latency();
      return startJob("pricing", {});
    },
    async importBilling(pull) {
      await latency();
      const acct = currentSettings(world(), mutable()).find((r) => r.resource === "Account" && r.target === pull.account);
      if (!acct) throw new ApiError("not_found", "Unknown billing account", 404);
      return startJob("billing", { ...pull });
    },
    async job(id) {
      await latency();
      const j = mutable().jobs.get(id);
      if (!j) throw new ApiError("not_found", "Unknown job", 404);
      // Jobs complete a few seconds after submission, like the server's worker loop.
      const done = Date.now() - Date.parse(j.available) > 3500;
      return done ? { ...j, status: "done", attempts: 1, updated: new Date().toISOString(), result: j.kind === "pricing" ? { candidate: null, unchanged: true } : { imported: true } } : { ...j, status: "pending" };
    },

    async *ask(conversation, question, period, signal) {
      const m = mutable();
      const turn = demoId(77, m.conversations.size * 100 + (m.conversations.get(conversation)?.length ?? 0));
      yield { event: "started", data: { turn } };
      await sleep(450, signal);
      const plan = planFor(question);
      const w = world();
      const prior = { ...period, start: new Date(2 * Date.parse(period.start) - Date.parse(period.end)).toISOString(), end: period.start };
      const ov: T.Overview = { as_of: new Date().toISOString(), current: totals(w, period), previous: totals(w, prior), capacity: period.node ? capacity(w, period.node) : null };
      const results: { tool: T.AgentTool; data: unknown }[] = [];
      for (const step of plan.steps) {
        if (signal.aborted) {
          yield { event: "cancelled", data: { turn } };
          return;
        }
        yield { event: "tool", data: step };
        await sleep(520 + Math.random() * 400, signal);
        const data = runTool(w, m, step, period, ov);
        results.push({ tool: step.tool, data });
        yield { event: "result", data: { tool: step.tool, data } };
      }
      const delta = BigInt(ov.current.confirmed_nano) - BigInt(ov.previous.confirmed_nano);
      const summary: T.AgentSummary = {
        change_nano: delta.toString(),
        text: plan.language === "ar" ? "الفرق بالمصروف المؤكد عن الفترة السابقة" : "Change in confirmed spending from the preceding period",
        evidence: "/v1/analytics/overview",
        causality: "unverified",
      };
      const list = m.conversations.get(conversation) ?? [];
      list.unshift({ turn, created: new Date().toISOString(), question, answer: { period, results, summary }, cancelled: false });
      m.conversations.set(conversation, list);
      yield { event: "complete", data: summary };
    },
    async conversation(id) {
      return mutable().conversations.get(id) ?? [];
    },
    async cancelTurn() {},
    async propose(input) {
      await latency();
      const w = world();
      const node = w.nodes.find((n) => n.node_id === input.node);
      if (!node) throw new ApiError("not_found", "Unknown node", 404);
      const m = mutable();
      const id = demoId(91, m.proposals.size + 1);
      let after: T.Proposal["after"];
      let before: T.Proposal["before"];
      if (input.operation === "threshold") {
        before = m.policies.has(node.node_id) ? { threshold: m.policies.get(node.node_id)! } : {};
        after = { threshold: input.percent, failure: "fail_closed", version: 0, reason: input.reason };
      } else {
        const dir = input.operation === "increase" ? 1n : input.operation === "reduce" ? -1n : 0n;
        const newLimit = input.operation === "set_limit" ? (input.limit_nano ?? node.limit_nano) : (node.limit_nano * (100n + dir * BigInt(input.percent))) / 100n;
        before = { limit_nano: node.limit_nano.toString(), suspended: node.suspended };
        after = {
          version: node.version,
          limit_nano: newLimit.toString(),
          suspended: input.operation === "pause" ? true : input.operation === "resume" ? false : node.suspended,
          escrow: null,
          reason: input.reason,
        };
      }
      const proposal: T.Proposal = { id, actor: "user:ops@northwind.example", node: node.node_id, name: node.name, before, after, version: node.version, expires: new Date(Date.now() + 5 * 60_000).toISOString() };
      m.proposals.set(id, { proposal, state: "pending" });
      audit("proposal", id, input.reason, proposal as unknown as Record<string, unknown>);
      return proposal;
    },
    async proposal(id) {
      const p = mutable().proposals.get(id);
      if (!p) throw new ApiError("not_found", "Unknown proposal", 404);
      const expired = p.state === "pending" && Date.parse(p.proposal.expires) <= Date.now();
      return { state: expired ? "expired" : p.state, proposal: p.proposal };
    },
    async decide(id, decision) {
      await latency();
      const m = mutable();
      const p = m.proposals.get(id);
      if (!p) throw new ApiError("not_found", "Unknown proposal", 404);
      if (p.state !== "pending" || Date.parse(p.proposal.expires) <= Date.now()) throw new ApiError("conflict", "Proposal no longer pending", 409);
      if (decision === "reject") {
        p.state = "rejected";
        audit("approval", id, "Rejected", { state: "rejected" });
        return { state: "rejected", proposal: p.proposal };
      }
      const node = world().nodes.find((n) => n.node_id === p.proposal.node);
      if (!node || node.version !== p.proposal.version) throw new ApiError("conflict", "Stale proposal: the budget changed after this proposal was prepared", 409);
      audit("approval", id, p.proposal.after.reason, {});
      if (p.proposal.after.threshold !== undefined) {
        m.policies.set(node.node_id, p.proposal.after.threshold);
        audit("Policy", node.node_id, p.proposal.after.reason, { threshold: p.proposal.after.threshold, failure: "fail_closed" });
      } else {
        applyBudget(node.node_id, {
          version: node.version,
          reason: p.proposal.after.reason,
          limit_nano: BigInt(p.proposal.after.limit_nano ?? node.limit_nano.toString()),
          suspended: Boolean(p.proposal.after.suspended),
          escrow: null,
        });
      }
      p.state = "approved";
      return { state: "approved", proposal: p.proposal };
    },

    subscribe(handler, status) {
      status("connecting");
      const open = setTimeout(() => status("open"), 300);
      const tick = setInterval(() => handler({ event: "invalidate", resources: ["jobs"] }), 30_000);
      return () => {
        clearTimeout(open);
        clearInterval(tick);
        status("closed");
      };
    },
  };

  function startJob(kind: string, args: Record<string, unknown>): string {
    const m = mutable();
    const id = demoId(23, m.jobs.size + 1);
    const now = new Date().toISOString();
    m.jobs.set(id, { id, kind, actor: "user:ops@northwind.example", status: "pending", attempts: 0, updated: now, available: now, result: null, args } as T.Job);
    return id;
  }

  function audit(resource: string, target: string, reason: string, configuration: Record<string, unknown>, previous: Record<string, unknown> | null = null) {
    const m = mutable();
    const version = m.audit.filter((a) => a.resource === resource && a.target === target).length + 1;
    m.audit.unshift({ actor: "user:ops@northwind.example", reason, target, version, resource, changed_at: new Date().toISOString(), previous, configuration });
  }

  function applyBudget(nodeId: string, input: T.BudgetUpdate): number {
    const node = world().nodes.find((n) => n.node_id === nodeId);
    if (!node) throw new ApiError("not_found", "Unknown node", 404);
    if (node.version !== input.version) throw new ApiError("conflict", "Conflicting change: the budget was modified by someone else", 409);
    const previous = { limit_nano: node.limit_nano.toString(), suspended: node.suspended, escrow: node.escrow };
    node.limit_nano = input.limit_nano;
    node.suspended = input.suspended;
    node.escrow = input.escrow ? "on" : "off";
    node.version += 1;
    audit("budget", nodeId, input.reason, { limit_nano: input.limit_nano.toString(), suspended: input.suspended, escrow: input.escrow ? "on" : "off", version: node.version }, previous);
    return node.version;
  }

  return api;
}

// ---------------------------------------------------------------------------------------------
// Query engine over the columnar world, mirroring the server's SQL semantics.

interface Filter {
  start: number;
  end: number;
  node: string | null;
  provider: string | null;
  model: string | null;
  tag: string | null;
  value: string | null;
}

function filterOf(p: T.PeriodInput): Filter {
  return { start: Date.parse(p.start), end: Date.parse(p.end), node: p.node ?? null, provider: p.provider ?? null, model: p.model ?? null, tag: p.tag ?? null, value: p.value ?? null };
}

function tagValue(w: World, i: number, tag: string): string | null {
  const c = w.cols;
  switch (tag) {
    case "project": return w.spec.projects[c.project[i]!]!.name;
    case "customer": return w.customers[c.customer[i]!]!;
    case "feature": return w.features[c.feature[i]!]!;
    case "agent": return w.spec.projects[c.project[i]!]!.agent;
    default: return null;
  }
}

function nodeMatches(w: World, i: number, node: string): boolean {
  return chainFor(w, i).some((l) => l.node_id === node);
}

function* matching(w: World, f: Filter): Generator<number> {
  const c = w.cols;
  // rows are sorted by time: binary search the start
  let lo = 0;
  let hi = c.n;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (c.at[mid]! < f.start) lo = mid + 1;
    else hi = mid;
  }
  for (let i = lo; i < c.n && c.at[i]! < f.end; i++) {
    const m = MODELS[c.model[i]!]!;
    if (f.provider && m.provider !== f.provider) continue;
    if (f.model && m.model !== f.model) continue;
    if (f.value && f.tag && tagValue(w, i, f.tag) !== f.value) continue;
    if (f.node && !nodeMatches(w, i, f.node)) continue;
    yield i;
  }
}

function totals(w: World, p: T.PeriodInput): T.Totals {
  const c = w.cols;
  let requests = 0, denied = 0, holds = 0, unpriced = 0;
  let confirmed = 0n, uncertain = 0n, provisional = 0n;
  let latest = 0;
  for (const i of matching(w, filterOf(p))) {
    requests++;
    const s = stateName(c.state[i]!);
    if (s === "DENIED") denied++;
    if (s === "HELD") holds++;
    if (s === "PARTIAL") unpriced++;
    confirmed += c.charged[i]!;
    uncertain += c.uncertain[i]!;
    provisional += c.provisional[i]!;
    latest = Math.max(latest, c.at[i]!);
  }
  const accepted = requests - denied;
  return {
    requests, denied, accepted, holds, unpriced,
    confirmed_nano: confirmed.toString(),
    uncertain_nano: uncertain.toString(),
    provisional_nano: provisional.toString(),
    cost_per_accepted_nano: accepted ? (confirmed / BigInt(accepted)).toString() : null,
    latest_request: latest ? new Date(latest).toISOString() : null,
  };
}

const TZ_CACHE = new Map<string, Intl.DateTimeFormat>();
function bucketLabel(ms: number, group: string, tz: string): string {
  let y: number, mo: number, d: number, h: number;
  if (tz === "UTC") {
    const dt = new Date(ms);
    y = dt.getUTCFullYear(); mo = dt.getUTCMonth() + 1; d = dt.getUTCDate(); h = dt.getUTCHours();
  } else {
    let fmt = TZ_CACHE.get(tz);
    if (!fmt) {
      fmt = new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23" });
      TZ_CACHE.set(tz, fmt);
    }
    const parts = Object.fromEntries(fmt.formatToParts(ms).map((x) => [x.type, x.value]));
    y = +parts.year!; mo = +parts.month!; d = +parts.day!; h = +parts.hour!;
  }
  const pad = (x: number) => String(x).padStart(2, "0");
  if (group === "hour") return `${y}-${pad(mo)}-${pad(d)} ${pad(h)}:00:00`;
  if (group === "day") return `${y}-${pad(mo)}-${pad(d)} 00:00:00`;
  if (group === "month") return `${y}-${pad(mo)}-01 00:00:00`;
  // ISO week starting Monday
  const date = new Date(Date.UTC(y, mo - 1, d));
  const dow = (date.getUTCDay() + 6) % 7;
  const monday = new Date(date.getTime() - dow * DAY_MS);
  return `${monday.getUTCFullYear()}-${pad(monday.getUTCMonth() + 1)}-${pad(monday.getUTCDate())} 00:00:00`;
}

function grouped(w: World, p: T.PeriodInput): T.Report {
  const c = w.cols;
  const group = p.group ?? "day";
  const tz = p.timezone ?? "UTC";
  const sums = new Map<string | null, { confirmed: bigint; provisional: bigint; units: bigint }>();
  const add = (label: string | null, confirmed: bigint, provisional: bigint, units = 0n) => {
    const s = sums.get(label) ?? { confirmed: 0n, provisional: 0n, units: 0n };
    s.confirmed += confirmed; s.provisional += provisional; s.units += units;
    sums.set(label, s);
  };
  let coverage = "Reservation creation time. Null label means unattributed.";
  for (const i of matching(w, filterOf(p))) {
    const m = MODELS[c.model[i]!]!;
    switch (group) {
      case "retry":
        coverage = "Posted attempt amounts";
        if (c.attempts[i]! >= 1) {
          add("initial", c.charged[i]! - c.retry[i]!, 0n);
          if (c.attempts[i]! > 1) add("retry", c.retry[i]!, 0n);
        }
        break;
      case "dimension": {
        coverage = "Confirmed usage units only";
        if (stateName(c.state[i]!) !== "SETTLED_EXACT") break;
        const cached = BigInt(c.cached[i]!);
        add("input.text", 0n, 0n, BigInt(c.input[i]!) - cached);
        if (cached) add("input.cache_read.text", 0n, 0n, cached);
        if (c.output[i]) add("output.text", 0n, 0n, BigInt(c.output[i]!));
        if (c.reasoning[i]) add("output.reasoning", 0n, 0n, BigInt(c.reasoning[i]!));
        break;
      }
      case "provider": add(m.provider, c.charged[i]!, c.provisional[i]!); break;
      case "model": add(m.model, c.charged[i]!, c.provisional[i]!); break;
      case "endpoint": add(m.api, c.charged[i]!, c.provisional[i]!); break;
      case "organization": add(w.spec.id, c.charged[i]!, c.provisional[i]!); break;
      case "credential": add(w.keys[c.project[i]!]?.key_id ?? null, c.charged[i]!, c.provisional[i]!); break;
      case "project": case "customer": case "feature": case "agent":
        add(tagValue(w, i, group), c.charged[i]!, c.provisional[i]!); break;
      case "tag": add(p.tag ? tagValue(w, i, p.tag) : null, c.charged[i]!, c.provisional[i]!); break;
      default: add(bucketLabel(c.at[i]!, group, tz), c.charged[i]!, c.provisional[i]!);
    }
  }
  const points = [...sums.entries()]
    .sort(([a], [b]) => (a === null ? 1 : b === null ? -1 : a < b ? -1 : a > b ? 1 : 0))
    .slice(p.offset ?? 0, (p.offset ?? 0) + (p.limit ?? 100))
    .map(([label, s]) => ({
      label,
      confirmed_nano: group === "dimension" ? null : s.confirmed.toString(),
      provisional_nano: group === "dimension" || group === "retry" ? null : s.provisional.toString(),
      units: group === "dimension" ? s.units.toString() : null,
    }));
  return { as_of: new Date().toISOString(), points, coverage };
}

function counterFor(w: World, nodeId: string, scope: string | null) {
  const c = w.cols;
  let spent = 0n, held = 0n, uncertain = 0n, provisional = 0n;
  const node = w.nodes.find((n) => n.node_id === nodeId)!;
  const start = node.window_kind === "lifetime" ? 0 : w.monthStart;
  for (const i of matching(w, { start, end: Infinity, node: nodeId, provider: null, model: null, tag: null, value: null })) {
    if (scope && JSON.stringify({ customer: w.customers[c.customer[i]!] }) !== scope) continue;
    const s = stateName(c.state[i]!);
    spent += c.charged[i]!;
    if (s === "HELD") held += c.bound[i]!;
    uncertain += c.uncertain[i]!;
    provisional += c.provisional[i]!;
  }
  return { spent, held, uncertain, provisional, start };
}

function windowEnd(w: World): string {
  const d = new Date(w.monthStart);
  return new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1)).toISOString();
}

function capacity(w: World, nodeId: string): T.CapacityRow[] {
  const node = w.nodes.find((n) => n.node_id === nodeId);
  if (!node) throw new ApiError("not_found", "Unknown node", 404);
  const k = counterFor(w, nodeId, null);
  const used = k.spent + k.held + k.uncertain;
  return [{
    node_id: node.node_id, parent_id: node.parent_id, name: node.name, version: node.version, window_kind: node.window_kind,
    suspended: node.suspended, scope_key: "", window_end: windowEnd(w), limit_nano: node.limit_nano.toString(),
    held_nano: k.held.toString(), spent_nano: k.spent.toString(), uncertain_nano: k.uncertain.toString(), escrow_nano: "0",
    remaining_nano: (node.limit_nano - used).toString(),
    utilization_percent: node.limit_nano ? ((Number(used) * 100) / Number(node.limit_nano)).toFixed(6) : null,
  }];
}

function requestRow(w: World, i: number): T.RequestRow {
  const c = w.cols;
  const m = MODELS[c.model[i]!]!;
  const p = w.spec.projects[c.project[i]!]!;
  const s = stateName(c.state[i]!);
  const at = c.at[i]!;
  const strictNode = w.nodes.find((n) => n.project === p.name && !n.perCustomer);
  const tags: Record<string, string> = { project: p.name, customer: w.customers[c.customer[i]!]!, feature: w.features[c.feature[i]!]! };
  if (p.agent) tags.agent = p.agent;
  return {
    reservation_id: requestId(w, i), logical_call_id: demoId(5, i), org_id: w.spec.id, api: m.api, provider: m.provider,
    model_requested: m.model, tags, chain: chainFor(w, i), flags: s === "PARTIAL" ? ["unpriced"] : [], state: s,
    created_at: new Date(at).toISOString(),
    terminal_at: s === "HELD" || s === "UNCERTAIN" || s === "PARTIAL" || s === "PROVISIONAL" ? null : new Date(at + c.latency[i]!).toISOString(),
    uncertain_at: s === "UNCERTAIN" || s === "PARTIAL" || s === "PROVISIONAL" ? new Date(at + 60_000).toISOString() : null,
    deadline: s === "HELD" ? new Date(at + 120_000).toISOString() : null,
    bound_nano: c.bound[i]!.toString(), bound_quality: m.provider === "google" ? "verified" : "provisional",
    hold_nano: s === "HELD" ? c.bound[i]!.toString() : "0", charged_nano: c.charged[i]!.toString(),
    uncertain_nano: c.uncertain[i]!.toString(), provisional_nano: c.provisional[i]!.toString(), written_off_nano: "0", overdraft_nano: "0",
    denied_node: s === "DENIED" ? strictNode?.node_id ?? null : null, denied_reason: s === "DENIED" ? "budget_exhausted" : null,
    resolution: s === "SETTLED_RESOLVED" ? "operator_writeoff" : null, durability_mode: "sync", declared_attempts: c.attempts[i]! || null, abandoned: false,
  };
}

function attemptRows(w: World, i: number): T.AttemptRow[] {
  const c = w.cols;
  const m = MODELS[c.model[i]!]!;
  const s = stateName(c.state[i]!);
  if (s === "DENIED") return [];
  const at = c.at[i]!;
  const rows: T.AttemptRow[] = [];
  const pricing = (charged: bigint, input: number, out: number, re: number): T.PricingRecord => ({
    lines: Object.entries({ "input.text": input - c.cached[i]!, "input.cache_read.text": c.cached[i]!, "output.text": out, "output.reasoning": re })
      .filter(([d, q]) => q > 0 && d in m.rates)
      .map(([d, q]) => ({ dimension: d, exact: `${BigInt(q) * m.rates[d]!}/1`, rule_id: `demo:${m.model}:${d}:v${m.model === "gemini-2.5-flash" && d === "input.text" && at > Date.now() - 30 * DAY_MS ? 2 : 1}`, multiplier_ids: [] })),
    model: m.model, provider: m.provider,
    catalogs: [{ version: "demo-1", catalog_id: "demo", fingerprint: "sha256:demo-active-41c0" }],
    quantities: { "input.text": input, output: out }, exact_total: `${charged}/1`, settled_nanos: charged.toString(),
  });
  const usage = (input: number, out: number, re: number, status: string): T.UsageRecord => ({
    api: m.api, model: m.model, source: "response", status, unknown: s === "PARTIAL" ? ["pricing"] : [], provider: m.provider,
    confirmed: Object.fromEntries(Object.entries({ "input.text": input, "output.text": out, "output.reasoning": re }).filter(([, v]) => v > 0)),
    estimated: {}, lower_bounds: {}, occurred_at: new Date(at).toISOString(),
  });
  if (c.attempts[i]! > 1) {
    const retry = c.retry[i]!;
    rows.push({ reservation_id: requestId(w, i), attempt_no: 1, intent_id: demoId(8, i), provider: m.provider, outcome: "exact", started_at: new Date(at).toISOString(), finished_at: new Date(at + 30_000).toISOString(), http_status: 504, error_class: "timeout", posted_nano: retry.toString(), charged_nano: retry.toString(), unpriced_code: null, usage: usage(Math.floor(c.input[i]! * 0.9), Math.floor(c.output[i]! * 0.35), Math.floor(c.reasoning[i]! * 0.5), "partial"), pricing: pricing(retry, Math.floor(c.input[i]! * 0.9), Math.floor(c.output[i]! * 0.35), Math.floor(c.reasoning[i]! * 0.5)) });
  }
  const main = c.charged[i]! - c.retry[i]!;
  const known = s === "SETTLED_EXACT" || s === "SETTLED_RESOLVED";
  rows.push({
    reservation_id: requestId(w, i), attempt_no: rows.length + 1, intent_id: demoId(9, i), provider: m.provider,
    outcome: known ? "exact" : s === "PARTIAL" ? "unpriced" : s === "HELD" ? null : "unknown",
    started_at: new Date(at + (rows.length ? 31_000 : 0)).toISOString(),
    finished_at: s === "HELD" || s === "UNCERTAIN" ? null : new Date(at + c.latency[i]!).toISOString(),
    http_status: known || s === "PARTIAL" ? 200 : null, error_class: s === "UNCERTAIN" ? "connection_reset" : null,
    posted_nano: known ? main.toString() : null, charged_nano: known ? main.toString() : null,
    unpriced_code: s === "PARTIAL" ? "model_not_in_catalog" : null,
    usage: known || s === "PARTIAL" ? usage(c.input[i]!, c.output[i]!, c.reasoning[i]!, "complete") : null,
    pricing: known ? pricing(main, c.input[i]!, c.output[i]!, c.reasoning[i]!) : null,
  });
  return rows;
}

function transitions(w: World, i: number): T.TransitionRow[] {
  const c = w.cols;
  const s = stateName(c.state[i]!);
  const at = c.at[i]!;
  const id = requestId(w, i);
  const t = (seq: number, ms: number, from: T.ReservationState | null, to: T.ReservationState, cause: string, detail: Record<string, unknown>): T.TransitionRow =>
    ({ reservation_id: id, seq, at: new Date(ms).toISOString(), from_state: from, to_state: to, cause_kind: cause, cause_id: cause === "admit" ? null : demoId(12, i * 10 + seq), detail });
  if (s === "DENIED") return [t(1, at, null, "DENIED", "admit", { bound_nano: c.bound[i]!.toString(), reason: "budget_exhausted" })];
  const rows = [t(1, at, null, "HELD", "admit", { bound_nano: c.bound[i]!.toString(), escrow_keys: 0 })];
  if (s === "HELD") return rows;
  if (s === "UNCERTAIN" || s === "PARTIAL") rows.push(t(2, at + 60_000, "HELD", s, s === "PARTIAL" ? "settle" : "deadline", { uncertain_nano: c.uncertain[i]!.toString() }));
  else if (s === "PROVISIONAL") {
    rows.push(t(2, at + 60_000, "HELD", "UNCERTAIN", "deadline", { uncertain_nano: c.provisional[i]!.toString() }));
    rows.push(t(3, at + 3 * DAY_MS, "UNCERTAIN", "PROVISIONAL", "provisional", { provisional_nano: c.provisional[i]!.toString(), policy: "settle_after_72h" }));
  } else {
    rows.push(t(2, at + c.latency[i]!, "HELD", "SETTLED_EXACT", "settle", { to: { charged: c.charged[i]!.toString() }, attempts: c.attempts[i]! }));
    if (s === "SETTLED_RESOLVED") rows.push(t(3, at + 5 * DAY_MS, "SETTLED_EXACT", "SETTLED_RESOLVED", "writeoff", { resolution: "operator" }));
  }
  return rows;
}

function journalFor(w: World, i: number): { journal: T.JournalRow[]; postings: T.PostingRow[] } {
  const c = w.cols;
  const s = stateName(c.state[i]!);
  const id = requestId(w, i);
  const at = c.at[i]!;
  const m = MODELS[c.model[i]!]!;
  const journal: T.JournalRow[] = [];
  const postings: T.PostingRow[] = [];
  const attempts = attemptRows(w, i);
  if (s === "SETTLED_EXACT" || s === "SETTLED_RESOLVED") {
    attempts.forEach((a) => {
      if (!a.posted_nano) return;
      const jid = demoId(13, i * 4 + a.attempt_no);
      const posted = new Date(at + c.latency[i]! + 2_000).toISOString();
      journal.push({ journal_id: jid, posted_at: posted, effective_at: new Date(at).toISOString(), source_kind: "event", source_id: demoId(14, i * 4 + a.attempt_no), reason: "certain charge from provider-reported usage", evidence_class: "E1", reservation_id: id, correction_of: null });
      postings.push({ journal_id: jid, leg: 1, account_id: ACCOUNTS.budget_spend, account_kind: "budget_spend", account_ref: "", amount_nano: a.posted_nano, reservation_id: id, attempt_no: a.attempt_no, pricing: a.pricing, exact_amount: `${a.posted_nano}/1` });
      postings.push({ journal_id: jid, leg: 2, account_id: ACCOUNTS.provider_payable, account_kind: "provider_payable", account_ref: m.provider, amount_nano: (-BigInt(a.posted_nano)).toString(), reservation_id: id, attempt_no: a.attempt_no, pricing: null, exact_amount: null });
    });
  } else if (s === "PROVISIONAL") {
    const jid = demoId(15, i);
    journal.push({ journal_id: jid, posted_at: new Date(at + 3 * DAY_MS).toISOString(), effective_at: new Date(at).toISOString(), source_kind: "policy", source_id: `provisional:${id}`, reason: "provisional settlement after resolution period (reversible)", evidence_class: "provisional_policy", reservation_id: id, correction_of: null });
    postings.push({ journal_id: jid, leg: 1, account_id: ACCOUNTS.provisional_charge, account_kind: "provisional_charge", account_ref: "", amount_nano: c.provisional[i]!.toString(), reservation_id: id, attempt_no: null, pricing: null, exact_amount: null });
    postings.push({ journal_id: jid, leg: 2, account_id: ACCOUNTS.uncertain_clearing, account_kind: "uncertain_clearing", account_ref: "", amount_nano: (-c.provisional[i]!).toString(), reservation_id: id, attempt_no: null, pricing: null, exact_amount: null });
  }
  return { journal, postings };
}

function detail(w: World, i: number): T.RequestDetail {
  const { journal, postings } = journalFor(w, i);
  return { request: requestRow(w, i), reservation_transitions: transitions(w, i), attempts: attemptRows(w, i), journal, postings };
}

function providerDay(w: World, provider: string, day: number): bigint {
  let total = 0n;
  for (const i of matching(w, { start: day, end: day + DAY_MS, node: null, provider, model: null, tag: null, value: null })) total += w.cols.charged[i]!;
  return total;
}

function reconciliationConfig(provider: string, day: string, certain: bigint, delta: bigint, revision: string, complete: boolean, exclusive: boolean): Record<string, unknown> {
  const reported = certain + delta;
  const epsilon = 10_000_000n;
  const outcome = delta > epsilon ? "provider_higher" : delta < -epsilon ? "provider_lower" : "matched";
  return {
    delta: delta.toString(), certain: certain.toString(), journal: outcome === "matched" ? null : demoId(16, Number((reported % 100000n + 100000n) % 100000n)),
    mapping: { provider, timezone: "UTC", delay_hours: 6, external_id: `${provider}-prod-billing` },
    outcome,
    evidence: { day, lines: [{ nano: reported.toString(), credit: false, source_id: `${provider}-usage-export` }], account: `acct-${provider}`, complete, revision, exclusive, epsilon_nano: epsilon.toString(), resolve_zero: false, coverage_attestation: "", gross_without_discounts: false },
    adjustment: outcome === "matched" ? "0" : delta.toString(), unresolved: "0", provisional: "0", zero_candidate: false,
  };
}

function seedMutable(w: World): Mutable {
  const audit: T.AuditRow[] = [];
  const today = Math.floor(w.now.getTime() / DAY_MS) * DAY_MS;
  const push = (daysAgo: number, resource: string, target: string, reason: string, configuration: Record<string, unknown>, actor = "user:ops@northwind.example", previous: Record<string, unknown> | null = null) =>
    audit.push({ actor, reason, target, version: 1, resource, changed_at: new Date(today - daysAgo * DAY_MS + 9.5 * 3_600_000).toISOString(), previous, configuration });

  // Reconciliation history: 14 provider-days per provider, derived from the same rows.
  const discrepancies: Record<string, Record<number, bigint>> = {
    google: { 3: 41_200_000_000n },
    anthropic: { 6: -12_500_000_000n },
    openai: { 9: 3_870_000_000n },
  };
  for (const provider of ["openai", "anthropic", "google"]) {
    for (let d = 13; d >= 2; d--) {
      const dayStart = today - d * DAY_MS;
      const certain = providerDay(w, provider, dayStart);
      if (certain === 0n) continue;
      const noise = (certain * BigInt((d * 7 + provider.length) % 5)) / 100_000n;
      const delta = discrepancies[provider]?.[d] ?? noise;
      const day = new Date(dayStart).toISOString().slice(0, 10);
      push(d - 1, "reconciliation", `${provider}/${day}`, delta === noise ? "Daily usage export" : "Daily usage export — discrepancy over tolerance", reconciliationConfig(provider, day, certain, delta, `export-${day}`, true, true), "job:billing-sync");
    }
  }
  const root = w.nodes[0]!;
  w.nodes.slice(1).forEach((n, k) => push(60 - k * 5, "budget", n.node_id, "Quarterly planning", { limit_nano: n.limit_nano.toString(), suspended: false }, "user:finance@northwind.example"));
  push(45, "Policy", root.node_id, "Early warning for finance", { threshold: 80, failure: "fail_closed" }, "user:finance@northwind.example");
  push(30, "active", "organization", "Gemini 2.5 Flash input price change", { fingerprint: "sha256:demo-active-41c0" }, "job:catalog-sync");
  push(20, "credential", w.keys[w.keys.length - 1]!.key_id, "Rotation after contractor offboarding", { revoked: true });
  audit.sort((a, b) => (a.changed_at < b.changed_at ? 1 : -1));

  const policies = new Map<string, number>([[root.node_id, 80]]);
  w.nodes.slice(1, 4).forEach((n) => policies.set(n.node_id, 80));
  const planPro = demoId(40, 1);
  const planStarter = demoId(40, 2);
  const ts = new Date(today - 90 * DAY_MS).toISOString();
  const plans: T.PlanRow[] = [
    { org_id: w.spec.id, plan_id: planPro, version: 2, name: "Pro", timezone: "UTC", day_limit_nano: "80000000000", week_limit_nano: "300000000000", month_limit_nano: "900000000000", strict: false, parent_id: w.nodes[1]?.node_id ?? null, valid_from: ts, valid_to: null },
    { org_id: w.spec.id, plan_id: planStarter, version: 1, name: "Starter", timezone: "UTC", day_limit_nano: "20000000000", week_limit_nano: "80000000000", month_limit_nano: "250000000000", strict: false, parent_id: w.nodes[1]?.node_id ?? null, valid_from: ts, valid_to: null },
  ];
  const customers: T.CustomerRow[] = w.customers.map((externalId, i) => {
    const planId = i % 2 === 0 ? planPro : planStarter;
    const status = externalId === "brightpath" ? "suspended" : "active";
    const overrides = i === 0 ? { day: "60000000000" } : {};
    if (i === 0 || status === "suspended") {
      audit.push({ actor: "user:finance@northwind.example", reason: i === 0 ? "Initial customer plan with individual day override" : "Suspended for non-payment review", target: externalId, version: 1, resource: "customer", changed_at: new Date(today - (i === 0 ? 45 : 7) * DAY_MS).toISOString(), previous: null, configuration: { plan_id: planId, status, overrides, timezone: "UTC" } });
    }
    return { org_id: w.spec.id, customer_id: demoId(44, i + 1), external_id: externalId, plan_id: planId, version: 1, status, timezone: "UTC", overrides, created_at: ts, updated_at: ts };
  });
  let estimate: T.EstimateRow | null = null;
  for (let i = w.cols.n - 1; i >= 0 && !estimate; i--) {
    if (w.cols.state[i] === 5 || w.cols.state[i] === 2) {
      estimate = { org_id: w.spec.id, evidence_id: demoId(47, 1), reservation_id: requestId(w, i), attempt_no: 1, evidence_class: "E2", kind: "client_estimate", amount_nano: (w.cols.bound[i]! / 2n).toString(), usage: { "input.text": w.cols.input[i]!, "output.text": w.cols.output[i]! }, source: "sdk-estimate", observed_at: new Date(w.cols.at[i]! + 60_000).toISOString(), recorded_at: new Date(w.cols.at[i]! + 90_000).toISOString(), actor: "user:ops@northwind.example", reason: "Client-side estimate recorded for comparison" };
    }
  }
  return {
    audit,
    proposals: new Map(),
    plans,
    customers,
    estimates: estimate ? [estimate] : [],
    redrives: [],
    views: [],
    failures: seedFailures(w),
    policies,
    seedPolicies: new Map(w.nodes.slice(1, 4).map((n) => [n.node_id, 80])),
    conversations: new Map(),
    users: [
      { login: "ops@northwind.example", role: "admin", subtree: null, enabled: true, version: 2 },
      { login: "finance@northwind.example", role: "admin", subtree: null, enabled: true, version: 1 },
      { login: "tutor-lead@northwind.example", role: "viewer", subtree: w.nodes[1]!.node_id, enabled: true, version: 0 },
      { login: "contractor@northwind.example", role: "viewer", subtree: null, enabled: false, version: 3 },
    ],
    sessions: [
      { public_id: "00000000-0000-4000-8000-0000000000d0", issued: new Date(Date.now() - 2 * 3_600_000).toISOString(), seen: new Date().toISOString() },
      { public_id: "00000000-0000-4000-8000-0000000000d1", issued: new Date(Date.now() - 3 * DAY_MS).toISOString(), seen: new Date(Date.now() - 20 * 3_600_000).toISOString() },
    ],
    writtenOff: new Set(),
    jobs: new Map(),
    activeCatalog: "sha256:demo-active-41c0",
  };
}

function searchRequests(w: World, query: T.RequestQuery): T.Page<T.RequestRow> {
  const c = w.cols;
  const limit = query.limit ?? 100;
  const sort = query.sort ?? "created_at";
  const order = query.order ?? "desc";
  let offset = query.offset ?? 0;
  if (query.cursor) {
    try {
      const cursor = JSON.parse(atob(query.cursor)) as { offset: number; sort: string; order: string };
      if (cursor.sort !== sort || cursor.order !== order) throw new Error("ordering changed");
      offset = cursor.offset;
    } catch {
      throw new ApiError("validation", "Invalid request cursor", 422);
    }
  }
  const start = query.from ? Date.parse(query.from) : -Infinity;
  const end = query.to ? Date.parse(query.to) : Infinity;
  const states = new Set(query.state ?? []);
  const q = (query.q ?? "").toLowerCase();
  const out: T.RequestRow[] = [];
  let skipped = 0;
  const indexes: number[] = [];
  for (let i = 0; i < c.n; i++) indexes.push(i);
  if (sort === "created_at") {
    if (order === "desc") indexes.reverse();
  } else {
    const direction = order === "asc" ? 1 : -1;
    const sortRows = new Map<number, T.RequestRow>();
    for (const index of indexes) sortRows.set(index, requestRow(w, index));
    indexes.sort((a, b) => {
      const left = sortRows.get(a)!;
      const right = sortRows.get(b)!;
      const x = left[sort];
      const y = right[sort];
      let compared: number;
      if (sort === "charged_nano" || sort === "bound_nano") {
        const xn = BigInt(x as string); const yn = BigInt(y as string);
        compared = xn === yn ? 0 : xn > yn ? 1 : -1;
      } else compared = String(x).localeCompare(String(y));
      return compared * direction || (c.at[a]! - c.at[b]!) * direction || requestId(w, a).localeCompare(requestId(w, b)) * direction;
    });
  }
  for (const i of indexes) {
    const row = requestRow(w, i);
    const at = c.at[i]!;
    if (query.from && at < start) continue;
    if (query.to && at >= end) continue;
    if (states.size && !states.has(row.state)) continue;
    if (query.provider && row.provider !== query.provider) continue;
    if (query.model && row.model_requested !== query.model) continue;
    if (query.project && row.tags.project !== query.project) continue;
    if (query.customer && row.tags.customer !== query.customer) continue;
    if (query.agent && row.tags.agent !== query.agent) continue;
    if (query.feature && row.tags.feature !== query.feature) continue;
    if (query.credential && (w.keys[c.project[i]!]?.key_id ?? "") !== query.credential) continue;
    if (query.node && !nodeMatches(w, i, query.node)) continue;
    if (q && !jsonbText(row).toLowerCase().includes(q)) continue;
    if (skipped < offset) { skipped++; continue; }
    out.push(row);
    if (out.length > limit) break;
  }
  const more = out.length > limit;
  return {
    items: out.slice(0, limit),
    offset,
    more,
    next_cursor: more ? btoa(JSON.stringify({ offset: offset + limit, sort, order })) : null,
  };
}

function records(w: World, m: Mutable, resource: T.RecordResource, query: T.PageQuery): T.Page<unknown> {
  const q = (query.q ?? "").toLowerCase();
  const limit = query.limit ?? 100;
  const offset = query.offset ?? 0;
  const page = (rows: unknown[]) => ({ items: rows.slice(offset, offset + limit), offset, more: rows.length > offset + limit });
  const match = (row: unknown) => !q || jsonbText(row).toLowerCase().includes(q);
  const c = w.cols;

  // Large collections: walk newest-first, materialize lazily, stop after one page.
  const scan = <R>(build: (i: number) => R[], cheap?: (i: number) => boolean): T.Page<R> => {
    const out: R[] = [];
    let skipped = 0;
    for (let i = c.n - 1; i >= 0; i--) {
      if (cheap && !cheap(i)) continue;
      for (const row of build(i)) {
        if (!match(row)) continue;
        if (skipped < offset) { skipped++; continue; }
        out.push(row);
        if (out.length > limit) return { items: out.slice(0, limit), offset, more: true };
      }
    }
    return { items: out, offset, more: false };
  };

  switch (resource) {
    case "requests":
      return scan((i) => [requestRow(w, i)]);
    case "ledger": {
      const adjustments = m.audit.filter((a) => a.resource === "reconciliation" && a.configuration.outcome !== "matched").map((a) => adjustmentJournal(a));
      const base = scan((i) => journalFor(w, i).journal, (i) => c.state[i] !== 1);
      if (offset === 0 && !q) {
        const merged = [...adjustments, ...base.items].sort((x, y) => (x.posted_at < y.posted_at ? 1 : -1)).slice(0, limit);
        return { items: merged, offset, more: true };
      }
      return base;
    }
    case "entries":
      return scan((i) => journalFor(w, i).postings, (i) => c.state[i] !== 1);
    case "attempts":
      return scan((i) => attemptRows(w, i));
    case "timeline":
      return scan((i) => transitions(w, i));
    case "budgets":
      return page(w.nodes.map((n) => ({
        node_id: n.node_id, parent_id: n.parent_id, name: n.name, version: n.version, selector: n.selector, strict: n.strict, suspended: n.suspended,
        window_kind: n.window_kind, window_tz: "UTC", window_anchor: null, window_seconds: null, limit_nano: n.limit_nano.toString(), escrow: n.escrow,
        escrow_grant_nano: n.escrow === "on" ? "5000000000" : null, escrow_idle_seconds: n.escrow === "on" ? 30 : null,
        escrow_exact_threshold_nano: n.escrow === "on" ? "50000000000" : null, valid_from: n.valid_from, valid_to: null, org_id: w.spec.id,
        ...failureColumns(m, n.node_id),
      })).filter(match));
    case "counters": {
      const rows: T.CounterRow[] = [];
      for (const n of w.nodes) {
        const scopes = n.perCustomer ? w.spec.projects.find((p) => p.name === n.project)!.customers.map(([cu]) => JSON.stringify({ customer: cu })) : [""];
        for (const scope of scopes) {
          const k = counterFor(w, n.node_id, scope || null);
          rows.push({ node_id: n.node_id, scope_key: scope, window_id: n.window_kind === "lifetime" ? "lifetime" : new Date(w.monthStart).toISOString().slice(0, 7), window_start: n.window_kind === "lifetime" ? null : new Date(w.monthStart).toISOString(), window_end: n.window_kind === "lifetime" ? null : windowEnd(w), limit_nano: n.limit_nano.toString(), held_nano: k.held.toString(), spent_nano: k.spent.toString(), uncertain_nano: k.uncertain.toString(), provisional_nano: k.provisional.toString(), escrow_nano: n.escrow === "on" ? "5000000000" : "0", escrow_on: n.escrow === "on", suspended: n.suspended, config_version: n.version });
        }
      }
      return page(rows.filter(match));
    }
    case "uncertain":
      return scan((i) => {
        const r = requestRow(w, i);
        return [{ reservation_id: r.reservation_id, provider: r.provider, model_requested: r.model_requested, state: r.state, created_at: r.created_at, uncertain_at: r.uncertain_at, charged_nano: r.charged_nano, uncertain_nano: r.uncertain_nano, provisional_nano: r.provisional_nano, flags: r.flags, org_id: w.spec.id }];
      }, (i) => c.state[i] === 2 || c.state[i] === 3 || c.state[i] === 5);
    case "holds":
      return scan((i) => {
        const r = requestRow(w, i);
        return [{ reservation_id: r.reservation_id, provider: r.provider, model_requested: r.model_requested, created_at: r.created_at, hold_nano: r.hold_nano, deadline: r.deadline, chain: r.chain }];
      }, (i) => c.state[i] === 4);
    case "unpriced":
      return scan((i) => [{ org_id: w.spec.id, reservation_id: requestId(w, i), attempt_no: 1, outcome_event_id: demoId(14, i), provider: MODELS[c.model[i]!]!.provider, unpriced_code: "model_not_in_catalog", usage: { api: "chat.completions", model: MODELS[c.model[i]!]!.model, source: "provider", status: "confirmed", unknown: [], provider: MODELS[c.model[i]!]!.provider, confirmed: { "input.text": c.input[i]!, "output.text": c.output[i]! }, estimated: {}, lower_bounds: {}, occurred_at: new Date(c.at[i]!).toISOString() } }], (i) => c.state[i] === 5);
    case "usage":
      return scan((i) => [{ kind: "attempt_finished", status: "priced", received_at: new Date(c.at[i]! + 1500).toISOString(), posted_at: new Date(c.at[i]! + 2500).toISOString(), reservation_id: requestId(w, i), priced: { basis: "confirmed", status: "priced", provider: MODELS[c.model[i]!]!.provider, settled_nano: c.charged[i]!.toString() } }], (i) => c.state[i] === 0);
    case "health": {
      const hour = totals(w, { start: new Date(Date.now() - 60_000).toISOString(), end: new Date().toISOString(), group: "day" } as T.PeriodInput);
      return page([{
        mode: "sync", backlog: 3, strict_ok: true, assumptions: ["S2:attested", "S3:attested", "S5:verified"],
        escrow_nano: "5000000000", audit_findings: 0, last_spool_contact: new Date(Date.now() - 4000).toISOString(),
        active_reservations: 4, oldest_pending_seconds: 2, facts_posted_last_minute: Math.max(hour.requests * 2, 37),
        failed_jobs: 1, admissions_last_minute: 142, admission_database_p50_us: 1800, admission_database_p95_us: 4200,
        admission_database_p99_us: 9100, ingestion_lag_p95_ms: 240, settlements_last_minute: 96,
        escrow_utilization_percent: "18.4", topology_changes: 1, last_topology_change_at: new Date(Date.now() - 12 * DAY_MS).toISOString(),
        worker_heartbeats: [
          { worker: "settlement", kind: "settlement", at: new Date(Date.now() - 9000).toISOString(), age_seconds: 9, detail: {} },
          { worker: "operations", kind: "operations", at: new Date(Date.now() - 4000).toISOString(), age_seconds: 4, detail: {} },
        ],
        active_workers: 2, db_time: new Date().toISOString(),
      }]);
    }
    case "jobs":
      return page([
        { id: demoId(20, 1), kind: "billing_sync", actor: "scheduler", args: { provider: "google" }, status: "done", attempts: 1, updated: new Date(Date.now() - 40 * 60_000).toISOString(), available: new Date(Date.now() - 41 * 60_000).toISOString(), result: { days: 1 } },
        { id: demoId(20, 2), kind: "billing_sync", actor: "scheduler", args: { provider: "openai" }, status: "failed", attempts: 3, updated: new Date(Date.now() - 95 * 60_000).toISOString(), available: new Date(Date.now() + 25 * 60_000).toISOString(), result: { error: "provider usage API returned 429; retry scheduled" } },
        { id: demoId(20, 3), kind: "catalog_sync", actor: "scheduler", args: {}, status: "done", attempts: 1, updated: new Date(Date.now() - 6 * 3_600_000).toISOString(), available: new Date(Date.now() - 6 * 3_600_000).toISOString(), result: { candidate: "sha256:demo-candidate-7d1e" } },
        { id: demoId(20, 4), kind: "alert_delivery", actor: "scheduler", args: { channel: "webhook" }, status: "running", attempts: 1, updated: new Date(Date.now() - 20_000).toISOString(), available: new Date(Date.now() - 20_000).toISOString(), result: null },
      ].filter(match));
    case "findings":
      return page([]);
    case "leases":
      return page([{ lease_id: demoId(21, 1), node_id: w.nodes[1]!.node_id, holder: "worker-a", state: "ACTIVE", granted_nano: "5000000000", used_nano: "1820000000", expires_at: new Date(Date.now() + 25_000).toISOString() }]);
    case "client-leases":
      return page(demoLeases(w, m).filter(match));
    case "repairs":
      return page([]);
    case "audit":
      return page(m.audit.filter(match));
    case "settings": {
      const rows: T.AuditRow[] = currentSettings(w, m);
      const active = m.activeCatalog === CANDIDATE;
      rows.push({ actor: "job:catalog-sync", reason: "Activated catalog", target: "organization", version: 2, resource: "active", changed_at: new Date(Date.now() - 30 * DAY_MS).toISOString(), previous: null, configuration: { layer: "organization", fingerprint: active ? CANDIDATE : "sha256:demo-active-41c0", changes: [], snapshot: catalogSnapshot(w.spec.id, w.now, active) } });
      if (!active) rows.push({ actor: "job:catalog-sync", reason: "Upstream price update", target: CANDIDATE, version: 1, resource: "candidate", changed_at: new Date(Date.now() - 6 * 3_600_000).toISOString(), previous: null, configuration: { layer: "organization", changes: [["anthropic/claude-haiku-4.5 output.text [] from 2026-06-01T00:00:00+00:00", "changes a price", true], ["openai/gpt-4.1-nano missing", "model referenced by usage is absent", false]], snapshot: catalogSnapshot(w.spec.id, w.now, true) } });
      return page(rows.filter(match));
    }
    case "customers":
      return page(m.customers.filter(match));
    case "plans":
      return page(m.plans.filter(match));
    case "customer-nodes":
      return page([]);
    case "estimates":
      return page(m.estimates.filter(match));
    case "redrives":
      return page(m.redrives.filter(match));
    case "alerts":
      return page(alertRows(w, m).filter(match));
    case "deliveries":
      return page(deliveryRows(w, m).filter(match));
    case "credentials":
      return page(w.keys.map(({ label: _label, ...k }) => ({ ...k, org_id: w.spec.id })).filter(match));
    case "organizations":
      return page([{ org_id: w.spec.id, name: w.spec.name, created_at: new Date(Date.now() - 120 * DAY_MS).toISOString(), admission_paused: false, uncertain_settle_after_seconds: 259200 }]);
    case "analytics":
      return page([]);
  }
  return page([]);
}

function alertRows(w: World, _m: Mutable): T.AlertRow[] {
  const node = (name: string) => w.nodes.find((n) => n.name === name) ?? w.nodes[0]!;
  const research = node(w.spec.strictProjects[0] ?? "");
  const k = counterFor(w, research.node_id, null);
  const pct = research.limit_nano ? Number(((k.spent + k.held + k.uncertain) * 100n) / research.limit_nano) : 0;
  const payload = (threshold?: number) => ({ node: research.node_id, window: new Date(w.monthStart).toISOString().slice(0, 7), scope: "", limit: research.limit_nano.toString(), spent: k.spent.toString(), ...(threshold ? { threshold } : {}) });
  const rows: T.AlertRow[] = [];
  if (pct >= 99) rows.push({ alert_id: demoId(30, 1), kind: "exhausted", payload: payload(), dedup_key: "research-exhausted", created_at: new Date(Date.now() - 5 * 3_600_000).toISOString(), delivered_at: new Date(Date.now() - 5 * 3_600_000 + 4000).toISOString() });
  rows.push({ alert_id: demoId(30, 3), kind: "discrepancy", payload: { delta: "41200000000", target: `google/${new Date(Date.now() - 3 * DAY_MS).toISOString().slice(0, 10)}` }, dedup_key: "google-recon", created_at: new Date(Date.now() - 2 * DAY_MS).toISOString(), delivered_at: null });
  if (pct >= 80) rows.push({ alert_id: demoId(30, 4), kind: "threshold", payload: payload(80), dedup_key: "research-80", created_at: new Date(Date.now() - 4 * DAY_MS).toISOString(), delivered_at: new Date(Date.now() - 4 * DAY_MS + 2000).toISOString() });
  rows.push({ alert_id: demoId(30, 5), kind: "catalog_failure", payload: {}, dedup_key: "sync:1", created_at: new Date(Date.now() - 6 * DAY_MS).toISOString(), delivered_at: new Date(Date.now() - 6 * DAY_MS + 9000).toISOString() });
  return rows;
}

function deliveryRows(w: World, m: Mutable): T.DeliveryRow[] {
  void w;
  const rows: T.DeliveryRow[] = [
    { alert_id: demoId(30, 1), channel: "webhook", attempt: 1, sent: true, at_time: new Date(Date.now() - 5 * 3_600_000 + 4000).toISOString(), retry_at: null, error_kind: null, status_code: null, kind: "exhausted" },
    { alert_id: demoId(30, 1), channel: "email", attempt: 1, sent: true, at_time: new Date(Date.now() - 5 * 3_600_000 + 5000).toISOString(), retry_at: null, error_kind: null, status_code: null, kind: "exhausted" },
    { alert_id: demoId(30, 3), channel: "webhook", attempt: 1, sent: false, at_time: new Date(Date.now() - 2 * DAY_MS + 1000).toISOString(), retry_at: new Date(Date.now() - 2 * DAY_MS + 60_000).toISOString(), error_kind: "http_5xx", status_code: 503, kind: "discrepancy" },
    { alert_id: demoId(30, 3), channel: "webhook", attempt: 2, sent: false, at_time: new Date(Date.now() - 2 * DAY_MS + 61_000).toISOString(), retry_at: new Date(Date.now() + 10 * 60_000).toISOString(), error_kind: "timeout", status_code: null, kind: "discrepancy" },
    { alert_id: demoId(30, 4), channel: "email", attempt: 1, sent: true, at_time: new Date(Date.now() - 4 * DAY_MS + 2000).toISOString(), retry_at: null, error_kind: null, status_code: null, kind: "threshold" },
    ...m.redrives.map((r) => ({ alert_id: r.alert_id, channel: r.channel, attempt: 3, sent: false, at_time: r.requested_at, retry_at: r.requested_at, error_kind: "pending_redrive", status_code: null, kind: "discrepancy" })),
  ];
  return rows.sort((a, b) => (a.at_time < b.at_time ? 1 : -1));
}

function notificationDiagnostics(w: World, m: Mutable): T.NotificationDiagnostics {
  const alerts = alertRows(w, m);
  const deliveries = deliveryRows(w, m);
  const settings = currentSettings(w, m);
  const channels = settings.filter((r) => r.resource === "channel").map<T.NotificationChannelDiagnostic>((r) => {
    const ds = deliveries.filter((d) => d.channel === r.target);
    const failed = ds.filter((d) => !d.sent);
    return {
      target: r.target, enabled: Boolean(r.configuration.enabled), version: r.version,
      delivery: { channel: r.target, attempts: ds.length, delivered: ds.filter((d) => d.sent).length, failed: failed.length, terminal_failed: failed.filter((d) => d.attempt >= 8).length, last_attempt: ds[0]?.at_time ?? null, next_retry: failed.map((d) => d.retry_at).filter(Boolean).sort()[0] ?? null, last_error: failed[0]?.error_kind ?? null, last_status_code: failed[0]?.status_code ?? null },
    };
  });
  const byChannel = new Map<string, T.NotificationDeliveryDiagnostic>();
  for (const d of deliveries) {
    const cur = byChannel.get(d.channel) ?? { channel: d.channel, attempts: 0, delivered: 0, failed: 0, terminal_failed: 0, last_attempt: null, next_retry: null, last_error: null, last_status_code: null };
    cur.attempts++;
    if (d.sent) cur.delivered++;
    else {
      cur.failed++;
      if (d.attempt >= 8) cur.terminal_failed++;
      if (!cur.last_error) cur.last_error = d.error_kind ?? null;
      if (!cur.last_status_code) cur.last_status_code = d.status_code ?? null;
      if (d.retry_at && (!cur.next_retry || d.retry_at < cur.next_retry)) cur.next_retry = d.retry_at;
    }
    if (!cur.last_attempt || d.at_time > cur.last_attempt) cur.last_attempt = d.at_time;
    byChannel.set(d.channel, cur);
  }
  return {
    channels,
    deliveries: [...byChannel.values()],
    totals: { alerts: alerts.length, delivered: alerts.filter((a) => a.delivered_at).length, pending_redrives: m.redrives.filter((r) => !r.consumed_at).length, failed_attempts: deliveries.filter((d) => !d.sent).length },
  };
}

function adjustmentJournal(a: T.AuditRow): T.JournalRow {
  const cfg = a.configuration as { journal?: string; delta?: string };
  return {
    journal_id: String(cfg.journal ?? demoId(16, 1)), posted_at: a.changed_at, effective_at: a.changed_at, source_kind: "operator",
    source_id: `reconciliation:${a.target}`, reason: `unattributed adjustment from aggregate provider billing ${a.target}`,
    evidence_class: "E3", reservation_id: null, correction_of: null,
  };
}

function runTool(w: World, m: Mutable, step: { tool: T.AgentTool; percent: number }, period: T.PeriodInput, ov: T.Overview): unknown {
  switch (step.tool) {
    case "summary": case "budget": case "uncertain": case "compare":
      return ov;
    case "simulate":
      return { estimate_nano: ((BigInt(ov.current.confirmed_nano) * BigInt(step.percent)) / 100n).toString(), assumption: "Constant unit rates and mix", volume_percent: step.percent };
    case "threshold": case "budget_change":
      return { suggestion: step.tool, requires_confirmation: true, proposal_api: "/v1/agent/proposals", target: period.node ?? w.nodes.find((n) => n.name === "AI Tutor")?.node_id ?? null };
    case "invoice":
      return { runs: [] };
    case "reconciliation":
      return { runs: m.audit.filter((a) => a.resource === "reconciliation").map((a) => ({ target: a.target, version: a.version, outcome: a.configuration.outcome, delta_nano: a.configuration.delta })).slice(0, 20) };
    case "notifications":
      return notificationDiagnostics(w, m);
    case "estimates":
      return { estimates: m.estimates.filter((e) => { const r = indexOfRequest(w, e.reservation_id); if (r < 0) return false; const at = w.cols.at[r]!; return at >= Date.parse(period.start) && at < Date.parse(period.end); }) };
    case "forecast": {
      const days = Math.round((Date.parse(period.end) - Date.parse(period.start)) / DAY_MS);
      if (!period.node || days < 7) return { available: false, reason: "Need complete active days and a single budget scope" };
      const cap = capacity(w, period.node)[0]!;
      const report = grouped(w, { ...period, group: "day", limit: 367, offset: 0 });
      const amounts = report.points.map((p) => BigInt(p.confirmed_nano ?? "0"));
      const total = amounts.reduce((s, x) => s + x, 0n);
      const remaining = BigInt(cap.remaining_nano) > 0n ? BigInt(cap.remaining_nano) : 0n;
      return { estimated_days: total ? Number((remaining * BigInt(days)) / total) : null, history_days: days, daily_range_nano: [amounts.reduce((a, b) => (b < a ? b : a), amounts[0] ?? 0n).toString(), amounts.reduce((a, b) => (b > a ? b : a), 0n).toString()], assumption: "Constant daily mean, no reset, changes or credits" };
    }
    default:
      return grouped(w, { ...period, group: step.tool as T.Group, limit: 20, offset: 0 });
  }
}

function demoCapabilities(): T.Capabilities {
  const base = { evidence: ["Demo fixture"], limitations: [], verified_on: null, base_url: null, protocol: "", doc: null, ignored_usage_counters: [] };
  return {
    role: "admin",
    providers: [
      { ...base, provider: "openai", api: "chat.completions", name: "OpenAI", kind: "native", usage: "documented", streaming: "documented", pricing: "provisional", upper_bound: "provisional", strict_eligible: false, sdk: "openai", sdk_integration: "documented", retry: "documented", dimensions: ["input.text", "input.cache_read.text", "output.text", "output.reasoning"], limitations: ["streamed usage requires stream_options.include_usage"] },
      { ...base, provider: "openai", api: "responses", name: "OpenAI", kind: "native", usage: "documented", streaming: "documented", pricing: "provisional", upper_bound: "provisional", strict_eligible: false, sdk: "openai", sdk_integration: "documented", retry: "documented", dimensions: ["input.text", "input.cache_read.text", "output.text", "output.reasoning"] },
      { ...base, provider: "openai", api: "embeddings", name: "OpenAI", kind: "native", usage: "documented", streaming: "unsupported", pricing: "provisional", upper_bound: "verified", strict_eligible: true, sdk: "openai", sdk_integration: "documented", retry: "documented", dimensions: ["input.text"] },
      { ...base, provider: "anthropic", api: "messages", name: "Anthropic", kind: "native", usage: "documented", streaming: "documented", pricing: "provisional", upper_bound: "provisional", strict_eligible: false, sdk: "anthropic", sdk_integration: "documented", retry: "documented", dimensions: ["input.text", "input.cache_read.text", "input.cache_write.text", "output.text"] },
      { ...base, provider: "google", api: "generate_content", name: "Google Gemini", kind: "native", usage: "documented", streaming: "documented", pricing: "verified", upper_bound: "verified", strict_eligible: true, sdk: "google-genai", sdk_integration: "documented", retry: "documented", dimensions: ["input.text", "output.text", "output.reasoning"] },
      { ...base, provider: "mistral", api: "chat.completions", name: "Mistral", kind: "openai_compatible", usage: "derived", streaming: "derived", pricing: "provisional", upper_bound: "unknown", strict_eligible: false, sdk: null, sdk_integration: "none", retry: "derived", dimensions: ["input.text", "output.text"], limitations: ["Protocol-compatible only; not differentially tested"] },
      { ...base, provider: "deepseek", api: "chat.completions", name: "DeepSeek", kind: "catalog_only", usage: "unknown", streaming: "unknown", pricing: "provisional", upper_bound: "unknown", strict_eligible: false, sdk: null, sdk_integration: "none", retry: "unknown", dimensions: [], limitations: ["Pricing metadata only"] },
    ],
    failure_policies: ["fail_closed", "client_lease", "fail_open"],
    client_lease: true,
    metered_model: true,
    unavailable: ["spool_depth", "cache_savings_without_baseline", "verified_root_cause"],
    billing: ["openai", "anthropic", "google_export", "csv"],
  };
}

/**
 * Mirrors PostgreSQL's `jsonb::text` rendering (", " and ": " separators, +00:00 offsets), which
 * the server's `q` search matches against, so structured search terms behave identically.
 */
export function jsonbText(v: unknown): string {
  if (v === null || v === undefined) return "null";
  if (typeof v === "string") {
    const m = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z$/.exec(v);
    if (m) {
      const frac = (m[2] ?? "").replace(/0+$/, "");
      return JSON.stringify(`${m[1]}${frac ? "." + frac : ""}+00:00`);
    }
    return JSON.stringify(v);
  }
  if (typeof v === "bigint") return v.toString();
  if (Array.isArray(v)) return `[${v.map(jsonbText).join(", ")}]`;
  // jsonb stores object keys shorter-first, then bytewise; its text form follows that order.
  if (typeof v === "object") return `{${Object.entries(v as Record<string, unknown>).sort(([a], [b]) => a.length - b.length || (a < b ? -1 : a > b ? 1 : 0)).map(([k, x]) => `${JSON.stringify(k)}: ${jsonbText(x)}`).join(", ")}}`;
  return JSON.stringify(v);
}

/** Audit resources that the server's current_settings view exposes as versioned settings. */
const SETTINGS_RESOURCES = new Set(["Policy", "Account", "reconciliation", "alert_state", "channel", "rejected", "recovery", "archive"]);

/** Mirrors the server's current_settings view: the latest version per (resource, target). */
function currentSettings(w: World, m: Mutable): T.AuditRow[] {
  const seeded: T.AuditRow[] = [];
  for (const [node, threshold] of m.seedPolicies) seeded.push({ actor: "user:finance@northwind.example", reason: "Threshold", target: node, version: 1, resource: "Policy", changed_at: new Date(Date.now() - 40 * DAY_MS).toISOString(), previous: null, configuration: { threshold, failure: "fail_closed" } });
  for (const provider of ["openai", "anthropic", "google"]) seeded.push({ actor: "user:finance@northwind.example", reason: "Billing account mapping", target: `acct-${provider}`, version: 1, resource: "Account", changed_at: new Date(Date.now() - 50 * DAY_MS).toISOString(), previous: null, configuration: { provider, external_id: `${provider}-prod-billing`, timezone: "UTC", delay_hours: 6 } });
  for (const target of ["ops-webhook", "finance-email"]) seeded.push({ actor: "user:finance@northwind.example", reason: "Delivery channel", target, version: 1, resource: "channel", changed_at: new Date(Date.now() - 60 * DAY_MS).toISOString(), previous: null, configuration: { enabled: true, target } });
  const latest = new Map<string, T.AuditRow>();
  for (const r of seeded) latest.set(`${r.resource}|${r.target}`, r);
  for (const r of [...m.audit].reverse()) {
    if (!SETTINGS_RESOURCES.has(r.resource)) continue;
    const k = `${r.resource}|${r.target}`;
    const prev = latest.get(k);
    latest.set(k, { ...r, version: (prev?.version ?? 0) + 1 });
  }
  void w;
  return [...latest.values()];
}

function settingVersion(w: World, m: Mutable, resource: string, target: string): number {
  return currentSettings(w, m).find((r) => r.resource === resource && r.target === target)?.version ?? 0;
}

/** Two budgets opt into client leases so that the lease screens have coherent data in the demo. */
function seedFailures(w: World): Map<string, DemoFailure> {
  const out = new Map<string, DemoFailure>();
  const root = w.nodes[0];
  const first = w.nodes[1];
  if (root) out.set(root.node_id, { policy: "client_lease", ack: false, lease: { amount: 40_000_000_000n, ttl: 900, percent: 50 } });
  if (first) out.set(first.node_id, { policy: "client_lease", ack: false, lease: { amount: 25_000_000_000n, ttl: 900, percent: 50 } });
  return out;
}

/** Demo-only lease facts. Amounts obey the server identity: amount = debited + outstanding + returned or stranded. */
function demoLeases(w: World, m: Mutable): T.ClientLeaseRow[] {
  const node = w.nodes[1];
  if (!node) return [];
  const f = m.failures.get(node.node_id);
  if (!f?.lease) return [];
  const now = Date.now();
  const iso = (offsetMs: number) => new Date(now + offsetMs).toISOString();
  const chain = [{ node_id: node.node_id }, ...(w.nodes[0] ? [{ node_id: w.nodes[0].node_id }] : [])] as T.ChainLink[];
  const amount = f.lease.amount;
  const row = (n: number, state: string, debited: bigint, out: bigint, stranded: bigint, created: number, expires: number, returned: number | null, renewals: number, holder: string): T.ClientLeaseRow => ({
    lease_id: demoId(52, n), holder_instance_id: holder, state, amount_nano: amount.toString(), debited_nano: debited.toString(), outstanding_nano: out.toString(), stranded_nano: stranded.toString(),
    strict: node.strict, ttl_seconds: f.lease!.ttl, renewals, created_at: iso(created), renewed_at: renewals ? iso(created + 400_000) : null, expires_at: iso(expires), returned_at: returned === null ? null : iso(returned),
    tags: { project: node.project ?? "" }, chain,
  });
  return [
    row(1, "HELD", amount * 36n / 100n, amount * 64n / 100n, 0n, -420_000, 480_000, null, 1, "api-7f9c4-1"),
    row(2, "HELD", amount * 8n / 100n, amount * 92n / 100n, 0n, -150_000, 750_000, null, 0, "worker-5b2e1-2"),
    row(3, "SETTLED_RESOLVED", amount * 71n / 100n, 0n, 0n, -4 * 3_600_000, -3 * 3_600_000, -3.1 * 3_600_000, 2, "api-7f9c4-0"),
    row(4, "UNCERTAIN", amount * 55n / 100n, 0n, amount * 45n / 100n, -2 * 3_600_000, -1.5 * 3_600_000, null, 0, "batch-c31aa-0"),
  ];
}
