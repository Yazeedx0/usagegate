import { describe, expect, it, vi } from "vitest";
import { UnsupportedError } from "./errors";
import { createHttpApi } from "./http";

const identity = {
  organization: "5f1c2a90-7d3e-4b8a-9c11-2e6f0b4d8a21",
  login: "ops",
  csrf: "csrf-token",
  role: "admin",
  subtree: null,
  session: "00000000-0000-4000-8000-0000000000d0",
};

function mockFetch(resolver: (url: string, init: RequestInit) => unknown) {
  const calls: { url: string; init: RequestInit }[] = [];
  const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const requestInit = init ?? {};
    calls.push({ url, init: requestInit });
    const body = resolver(url, requestInit);
    if (body instanceof Response) return body;
    return new Response(JSON.stringify(body ?? {}), { status: 200, headers: { "Content-Type": "application/json" } });
  });
  return { fetchImpl: fetchImpl as unknown as typeof fetch, calls };
}

function headersOf(init: RequestInit): Headers {
  return new Headers(init.headers);
}

describe("createHttpApi new backend operations", () => {
  it("sends CSRF and exact bigint bodies to customer, estimate and notification endpoints", async () => {
    const { fetchImpl, calls } = mockFetch((url) => {
      if (url === "/v1/auth/login") return identity;
      if (url.endsWith("/bulk")) return { created: 2, updated: 0, total: 2 };
      if (url.endsWith("/estimates")) return "00000000-0000-4000-8000-0000000000e2";
      if (url.includes("/redrive")) return { redrive_id: "00000000-0000-4000-8000-0000000000r1" };
      if (url.includes("/notification")) return {};
      if (url.includes("/customers/")) return { customer: {}, plan: null, nodes: [], history: [] };
      if (url.includes("/history")) return { versions: [], configuration_history: [] };
      return 2;
    });
    const api = createHttpApi({ fetchImpl });
    await api.login({ organization: identity.organization, login: "ops", password: "password" }, "challenge");
    const plan = "00000000-0000-4000-8000-000000000001";
    await api.savePlan(plan, { version: 0, reason: "Create", name: "Pro", timezone: "UTC", day_limit_nano: 2_000_000_000n, week_limit_nano: null, month_limit_nano: 10_000_000_000n, strict: false, parent: null });
    await api.saveCustomer("acme-edu", { version: 0, reason: "Assign", plan, timezone: "UTC", overrides: { day: 1_500_000_000n }, suspended: false });
    const bulk = await api.bulkCustomers({ version: 0, reason: "Bulk", plan, timezone: "UTC", suspended: false, external_ids: ["a", "b"], items: [] });
    expect(bulk).toEqual({ created: 2, updated: 0, total: 2 });
    await api.customerDetail("acme-edu");
    await api.customerUsage("acme-edu", { start: "2026-01-01T00:00:00Z", end: "2026-01-02T00:00:00Z" });
    await api.budgetHistory(plan);
    const estimateId = await api.recordEstimate("00000000-0000-4000-8000-0000000000aa", { version: 0, reason: "Estimate", amount_nano: 1_234_000_000n, source: "sdk-estimate", usage: {} });
    expect(estimateId).toBe("00000000-0000-4000-8000-0000000000e2");
    await api.notificationDiagnostics();
    await api.notificationDeliveries({ alert: "a1", channel: "webhook", limit: 20 });
    await api.redriveAlert("a1", { channel: "webhook", reason: "Retry" });

    const paths = calls.map((c) => `${c.init.method} ${c.url}`);
    expect(paths).toContain("PUT /v1/manage/plans/" + plan);
    expect(paths).toContain("PUT /v1/manage/customers/acme-edu");
    expect(paths).toContain("POST /v1/manage/customers/bulk");
    expect(paths).toContain("GET /v1/manage/customers/acme-edu");
    expect(paths).toContain("GET /v1/manage/customers/acme-edu/usage?start=2026-01-01T00%3A00%3A00Z&end=2026-01-02T00%3A00%3A00Z");
    expect(paths).toContain("GET /v1/manage/budgets/" + plan + "/history");
    expect(paths).toContain("POST /v1/manage/reservations/00000000-0000-4000-8000-0000000000aa/estimates");
    expect(paths).toContain("GET /v1/notifications/diagnostics");
    expect(paths).toContain("GET /v1/notifications/deliveries?alert=a1&channel=webhook&limit=20");
    expect(paths).toContain("POST /v1/notifications/alerts/a1/redrive");
    for (const call of calls) {
      if (call.init.method === "GET" || call.url.endsWith("/v1/auth/login")) continue;
      expect(headersOf(call.init).get("X-CSRF-Token"), call.url).toBe("csrf-token");
    }
    const planBody = JSON.parse(String(calls.find((c) => c.url.endsWith("/plans/" + plan))!.init.body)) as { day_limit_nano: number };
    expect(planBody.day_limit_nano).toBe(2_000_000_000);
    const estimateBody = JSON.parse(String(calls.find((c) => c.url.endsWith("/estimates"))!.init.body)) as { amount_nano: number };
    expect(estimateBody.amount_nano).toBe(1_234_000_000);
  });

  it("issues credentials, runs first-admin setup and searches requests with structured filters", async () => {
    const { fetchImpl, calls } = mockFetch((url) => {
      if (url === "/v1/auth/login") return identity;
      if (url.includes("/setup/administrator")) return { status: "created", organization: identity.organization, login: "owner" };
      if (url.endsWith("/manage/credentials")) return { key_id: "k1", token: "ugk_k1_secret" };
      if (url.startsWith("/v1/requests?")) return { items: [], offset: 0, more: false, total: null };
      return {};
    });
    const api = createHttpApi({ fetchImpl });
    await api.login({ organization: identity.organization, login: "ops", password: "password" }, "challenge");
    await api.setupAdministrator({ organization: identity.organization, organizationName: "New Org", login: "owner", password: "password-123456", bootstrapToken: "bootstrap-token" });
    const setupCall = calls.find((c) => c.url.includes("/setup/administrator"))!;
    expect(headersOf(setupCall.init).get("X-Bootstrap-Token")).toBe("bootstrap-token");
    expect(JSON.parse(String(setupCall.init.body))).toMatchObject({ organization: identity.organization, organization_name: "New Org", login: "owner" });
    const key = await api.issueCredential({ version: 0, reason: "test", scopes: ["read"], subtree: null, expires: null, replaces: null });
    expect(key).toEqual({ key_id: "k1", token: "ugk_k1_secret" });
    await api.requests({ from: "2026-01-01T00:00:00Z", to: "2026-01-02T00:00:00Z", state: ["DENIED", "HELD"], provider: "openai", project: "AI Tutor", limit: 50, offset: 10 });
    const requestCall = calls.find((c) => c.url.startsWith("/v1/requests?"))!;
    const params = new URL(requestCall.url, "https://local").searchParams;
    expect(params.getAll("state")).toEqual(["DENIED", "HELD"]);
    expect(params.get("from")).toBe("2026-01-01T00:00:00Z");
    expect(params.get("provider")).toBe("openai");
    expect(params.get("project")).toBe("AI Tutor");
    expect(params.get("offset")).toBe("10");
  });

  it("uses request cursors, filtered exports, resource search and versioned server views", async () => {
    const { fetchImpl, calls } = mockFetch((url) => {
      if (url === "/v1/auth/login") return identity;
      if (url.startsWith("/v1/requests/export")) return new Response("reservation_id\nabc\n", { status: 200, headers: { "Content-Type": "text/csv" } });
      if (url.startsWith("/v1/search")) return [];
      if (url === "/v1/views?page=requests") return [];
      if (url.startsWith("/v1/views/")) return { view_id: "v1", name: "Denied", page: "requests", query: { state: "DENIED" }, version: 1, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" };
      return { items: [], offset: 0, more: false, next_cursor: null };
    });
    const api = createHttpApi({ fetchImpl });
    await api.login({ organization: identity.organization, login: "ops", password: "password" }, "challenge");
    await api.requests({ state: ["DENIED"], sort: "charged_nano", order: "asc", cursor: "opaque", limit: 50 });
    await api.exportRequests({ provider: "openai", state: ["SETTLED_EXACT"] });
    await api.searchResources("acme");
    await api.views("requests");
    await api.saveView("v1", { name: "Denied", page: "requests", query: { state: "DENIED" }, version: 0 });
    await api.deleteView("v1", 1);
    const paths = calls.map((call) => `${call.init.method} ${call.url}`);
    expect(paths.some((path) => path.includes("sort=charged_nano") && path.includes("cursor=opaque"))).toBe(true);
    expect(paths).toContain("GET /v1/requests/export?state=SETTLED_EXACT&provider=openai");
    expect(paths).toContain("GET /v1/search?q=acme&limit=12");
    expect(paths).toContain("GET /v1/views?page=requests");
    expect(paths).toContain("PUT /v1/views/v1");
    expect(paths).toContain("DELETE /v1/views/v1?version=1");
    for (const call of calls.filter((item) => item.init.method === "PUT" || item.init.method === "DELETE")) {
      expect(headersOf(call.init).get("X-CSRF-Token")).toBe("csrf-token");
    }
  });

  it("maps missing newer routes to an explicit UnsupportedError", async () => {
    const { fetchImpl } = mockFetch((url) => {
      if (url === "/v1/auth/login") return identity;
      if (url.includes("/customers/acme")) return new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 });
      return {};
    });
    const api = createHttpApi({ fetchImpl });
    await api.login({ organization: identity.organization, login: "ops", password: "password" }, "challenge");
    await expect(api.customerDetail("acme")).rejects.toBeInstanceOf(UnsupportedError);
  });
});
