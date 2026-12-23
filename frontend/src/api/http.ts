import type { ConnectionStatus, UsageGateApi } from "./client";
import { ApiError, UnsupportedError, isApiError, kindForStatus } from "./errors";
import { readSse } from "./sse";
import type * as T from "./types";
import { parseJson, stringifyJson } from "@/lib/json";

interface HttpOptions {
  /** Origin prefix; empty for same-origin (production and the dev proxy). */
  base?: string;
  /** Called once when the server reports the session is gone, so the shell can show login. */
  onSessionExpired?: () => void;
  fetchImpl?: typeof fetch;
}

type Method = "GET" | "POST" | "PUT" | "DELETE";

/**
 * Real API binding. Session cookie is HttpOnly and never visible here; the CSRF token returned by
 * login/me lives only in this closure (memory) and is sent as X-CSRF-Token on unsafe methods.
 */
export function createHttpApi(options: HttpOptions = {}): UsageGateApi {
  const base = options.base ?? "";
  const doFetch = options.fetchImpl ?? ((...args: Parameters<typeof fetch>) => fetch(...args));
  let csrf = "";
  let expiredNotified = false;

  function remember(identity: T.Identity): T.Identity {
    csrf = identity.csrf;
    expiredNotified = false;
    return identity;
  }

  async function raw(method: Method, path: string, body?: unknown, signal?: AbortSignal, extra?: HeadersInit): Promise<Response> {
    const headers = new Headers(extra);
    headers.set("Accept", "application/json");
    if (body !== undefined) headers.set("Content-Type", "application/json");
    if (method !== "GET" && csrf && !headers.has("X-CSRF-Token")) headers.set("X-CSRF-Token", csrf);
    let response: Response;
    try {
      response = await doFetch(base + path, {
        method,
        headers,
        body: body === undefined ? undefined : stringifyJson(body),
        credentials: "same-origin",
        cache: "no-store",
        signal,
      });
    } catch (error) {
      if (signal?.aborted) throw new ApiError("aborted", "Request cancelled");
      throw new ApiError("network", "The UsageGate server could not be reached", 0, String((error as Error)?.name ?? ""));
    }
    if (!response.ok) throw await toError(response);
    return response;
  }

  async function toError(response: Response): Promise<ApiError> {
    let message = `Request failed (${response.status})`;
    let code: string | undefined;
    const fields: { path: string; message: string }[] = [];
    try {
      const body = parseJson<{ detail?: unknown; error?: { code?: string; message?: string } }>(await response.text());
      if (typeof body.detail === "string") message = body.detail;
      else if (Array.isArray(body.detail)) {
        message = "Some fields are invalid";
        for (const item of body.detail as { loc?: unknown[]; msg?: string }[]) {
          fields.push({ path: (item.loc ?? []).slice(1).join("."), message: item.msg ?? "Invalid" });
        }
      } else if (body.error) {
        message = body.error.message ?? message;
        code = body.error.code;
      }
    } catch {
      // Non-JSON error bodies are not shown: they may be proxy pages.
    }
    const kind = kindForStatus(response.status);
    if (kind === "unauthenticated" && !expiredNotified) {
      expiredNotified = true;
      csrf = "";
      options.onSessionExpired?.();
    }
    return new ApiError(kind, message, response.status, code, fields);
  }

  async function json<R>(method: Method, path: string, body?: unknown, signal?: AbortSignal, extra?: HeadersInit): Promise<R> {
    const response = await raw(method, path, body, signal, extra);
    if (response.status === 204) return undefined as R;
    const text = await response.text();
    return (text ? parseJson<R>(text) : undefined) as R;
  }

  /**
   * Routes added in newer server versions: a framework-level 404/405 (no such route) becomes an
   * explicit "not available on this server" state instead of a generic failure. Domain 404s such
   * as "Unknown alert" carry their own detail and pass through unchanged.
   */
  async function newer<R>(feature: string, call: Promise<R>): Promise<R> {
    try {
      return await call;
    } catch (error) {
      if (isApiError(error) && ((error.status === 404 && error.message === "Not Found") || error.status === 405)) {
        throw new UnsupportedError("G-VERSION", `This server version does not provide ${feature}. Upgrade the UsageGate server to enable it.`);
      }
      throw error;
    }
  }

  const qs = (q: T.PageQuery = {}) => {
    const p = new URLSearchParams();
    if (q.q) p.set("q", q.q);
    p.set("limit", String(q.limit ?? 100));
    p.set("offset", String(q.offset ?? 0));
    return p.toString();
  };
  const requestQs = (query: T.RequestQuery, paginate = true) => {
    const p = new URLSearchParams();
    if (query.q) p.set("q", query.q);
    if (query.from) p.set("from", query.from);
    if (query.to) p.set("to", query.to);
    for (const state of query.state ?? []) p.append("state", state);
    for (const key of ["provider", "model", "node", "project", "customer", "agent", "feature", "credential"] as const) {
      if (query[key]) p.set(key, query[key]!);
    }
    if (query.sort) p.set("sort", query.sort);
    if (query.order) p.set("order", query.order);
    if (query.cursor) p.set("cursor", query.cursor);
    if (paginate) {
      p.set("limit", String(query.limit ?? 100));
      p.set("offset", String(query.offset ?? 0));
    }
    return p.toString();
  };

  return {
    mode: "live",

    async challenge() {
      return (await json<{ csrf: string }>("GET", "/v1/auth/challenge")).csrf;
    },
    async login(input, challenge) {
      return remember(await json<T.Identity>("POST", "/v1/auth/login", input, undefined, { "X-CSRF-Token": challenge }));
    },
    async me() {
      return remember(await json<T.Identity>("GET", "/v1/auth/me"));
    },
    async logout() {
      await json("POST", "/v1/auth/logout");
      csrf = "";
    },
    changePassword: (current, replacement) => json("PUT", "/v1/auth/password", { current, replacement }),
    sessions: () => json("GET", "/v1/auth/sessions"),
    revokeSession: (id) => json("DELETE", `/v1/auth/sessions/${encodeURIComponent(id)}`),
    users: () => json("GET", "/v1/auth/users"),
    saveUser: (input) => json("PUT", "/v1/auth/users", input),
    async setupAdministrator(input) {
      await json("POST", "/v1/setup/administrator", {
        organization: input.organization,
        organization_name: input.organizationName || null,
        login: input.login,
        password: input.password,
      }, undefined, { "X-Bootstrap-Token": input.bootstrapToken });
    },

    capabilities: () => json("GET", "/v1/capabilities"),
    async ready() {
      try {
        await raw("GET", "/readyz");
        return true;
      } catch {
        return false;
      }
    },

    overview: (period, signal) => json("POST", "/v1/analytics/overview", period, signal),
    spending: (period, signal) => json("POST", "/v1/analytics/spending", period, signal),
    async exportCsv(period) {
      return (await raw("POST", "/v1/analytics/export", period)).blob();
    },

    records: (resource, query, signal) => json("GET", `/v1/records/${resource}?${qs(query)}`, undefined, signal),
    requests: (query = {}, signal) => json("GET", `/v1/requests?${requestQs(query)}`, undefined, signal),
    exportRequests: async (query = {}) => (await raw("GET", `/v1/requests/export?${requestQs(query, false)}`)).blob(),
    requestDetail: (id, signal) => json("GET", `/v1/requests/${encodeURIComponent(id)}`, undefined, signal),
    searchResources: (query, signal) => newer("global resource search", json("GET", `/v1/search?q=${encodeURIComponent(query)}&limit=12`, undefined, signal)),
    views: (page, signal) => newer("server-backed saved views", json("GET", `/v1/views?page=${page}`, undefined, signal)),
    saveView: (id, input) => newer("server-backed saved views", json("PUT", `/v1/views/${encodeURIComponent(id)}`, input)),
    deleteView: async (id, version) => {
      await newer("server-backed saved views", json("DELETE", `/v1/views/${encodeURIComponent(id)}?version=${version}`));
    },

    createBudget: (node, input) => json("POST", `/v1/manage/budgets/${node}`, input),
    updateBudget: (node, input) => json("PUT", `/v1/manage/budgets/${node}`, input),
    setPolicy: (node, input) => json("PUT", `/v1/manage/settings/${node}`, input),
    setFailurePolicy: (node, input) => newer("failure policies", json("PUT", `/v1/manage/budgets/${node}/failure-policy`, input)),
    setAccount: (account, input) => json("PUT", `/v1/manage/settings/${account}`, input),
    renameOrganization: (input) => json("PUT", "/v1/manage/organization", input),
    createProject: (id, input) => json("POST", `/v1/manage/projects/${id}`, input),
    issueCredential: (input) => json("POST", "/v1/manage/credentials", input),
    revokeCredential: (key, input) => json("POST", `/v1/manage/credentials/${encodeURIComponent(key)}/revoke`, input),
    approveCatalog: (digest, input) => json("POST", `/v1/manage/catalog/${encodeURIComponent(digest)}/approve`, input),
    reconcile: (invoice) => json("POST", "/v1/manage/reconciliation", invoice),
    writeOff: (reservation, input) => json("POST", `/v1/manage/reservations/${reservation}/writeoff`, input),
    rejectCatalog: (digest, input) => newer("catalog rejection", json("POST", `/v1/manage/catalog/${encodeURIComponent(digest)}/reject`, input)),
    archiveBudget: (node, input) => newer("budget archiving", json("POST", `/v1/manage/budgets/${node}/archive`, input)),
    renameBudget: (node, input) => newer("budget renaming", json("PUT", `/v1/manage/budgets/${node}/name`, input)),
    setBudgetWindow: (node, input) => newer("budget window changes", json("PUT", `/v1/manage/budgets/${node}/window`, input)),
    async recoverPrice(reservation, input) {
      const nanos = await newer("price recovery", json<string>("POST", `/v1/manage/reservations/${reservation}/recover`, input));
      return BigInt(nanos);
    },
    setAlertState: (alert, input) => newer("alert acknowledgement", json("PUT", `/v1/alerts/${alert}`, input)),
    channels: () => newer("notification channels", json("GET", "/v1/notifications/channels")),
    setChannel: (input) => newer("notification channels", json("PUT", "/v1/notifications/channels", input)),
    notificationDiagnostics: () => newer("notification diagnostics", json("GET", "/v1/notifications/diagnostics")),
    notificationDeliveries: (query = {}) => {
      const p = new URLSearchParams();
      if (query.alert) p.set("alert", query.alert);
      if (query.channel) p.set("channel", query.channel);
      if (query.limit) p.set("limit", String(query.limit));
      const suffix = p.toString() ? `?${p.toString()}` : "";
      return newer("delivery history", json("GET", `/v1/notifications/deliveries${suffix}`));
    },
    redriveAlert: (alert, input) => newer("notification redrive", json("POST", `/v1/notifications/alerts/${encodeURIComponent(alert)}/redrive`, input)),
    savePlan: (plan, input) => newer("customer plan templates", json("PUT", `/v1/manage/plans/${encodeURIComponent(plan)}`, input)),
    saveCustomer: (externalId, input) => newer("customer management", json("PUT", `/v1/manage/customers/${encodeURIComponent(externalId)}`, input)),
    bulkCustomers: (input) => newer("bulk customer management", json("POST", "/v1/manage/customers/bulk", input)),
    customerDetail: (externalId) => newer("customer detail", json("GET", `/v1/manage/customers/${encodeURIComponent(externalId)}`)),
    customerUsage: (externalId, query = {}) => {
      const p = new URLSearchParams();
      if (query.start) p.set("start", query.start);
      if (query.end) p.set("end", query.end);
      const suffix = p.toString() ? `?${p.toString()}` : "";
      return newer("customer usage history", json("GET", `/v1/manage/customers/${encodeURIComponent(externalId)}/usage${suffix}`));
    },
    budgetHistory: (node) => newer("budget configuration history", json("GET", `/v1/manage/budgets/${encodeURIComponent(node)}/history`)),
    recordEstimate: (reservation, input) => newer("E2 client estimate evidence", json("POST", `/v1/manage/reservations/${reservation}/estimates`, input)),
    syncPricing: () => newer("pricing sync", json("POST", "/v1/pricing/sync")),
    importBilling: (pull) => newer("billing imports", json("POST", "/v1/billing/imports", pull)),
    job: (id, signal) => newer("job status", json("GET", `/v1/jobs/${id}`, undefined, signal)),

    async *ask(conversation, question, period, signal) {
      const response = await raw(
        "POST",
        `/v1/agent/conversations/${conversation}`,
        { question, period },
        signal,
        { Accept: "text/event-stream" },
      );
      if (!response.body) throw new ApiError("server", "Empty investigation stream");
      for await (const frame of readSse(response.body, signal)) {
        yield { event: frame.event, data: parseJson(frame.data) } as T.AgentEvent;
      }
    },
    conversation: (id) => json("GET", `/v1/agent/conversations/${id}`),
    cancelTurn: (turn) => json("DELETE", `/v1/agent/turns/${turn}`),
    propose: (input) => json("POST", "/v1/agent/proposals", input),
    proposal: (id) => json("GET", `/v1/agent/proposals/${id}`),
    decide: (id, decision) => json("POST", `/v1/agent/proposals/${id}/${decision}`),

    subscribe(handler, status) {
      let source: EventSource | null = null;
      let closed = false;
      const open = () => {
        status("connecting");
        source = new EventSource(`${base}/v1/events`, { withCredentials: true });
        source.onopen = () => status("open");
        source.onerror = () => {
          // EventSource reconnects by itself (it resends Last-Event-ID).
          if (!closed) status(source?.readyState === EventSource.CLOSED ? "closed" : "reconnecting");
        };
        source.addEventListener("invalidate", (e) => {
          const data = parseJson<{ resources?: string[] }>((e as MessageEvent<string>).data);
          handler({ event: "invalidate", resources: data.resources ?? [] });
        });
        source.addEventListener("revoked", () => {
          handler({ event: "revoked", resources: [] });
          source?.close();
          status("closed");
        });
      };
      open();
      return () => {
        closed = true;
        source?.close();
        status("closed");
      };
    },
  } satisfies UsageGateApi & { subscribe: (h: (e: T.RealtimeEvent) => void, s: (s: ConnectionStatus) => void) => () => void };
}
