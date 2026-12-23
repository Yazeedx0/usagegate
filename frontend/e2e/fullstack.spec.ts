import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { randomBytes, randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { formatUsd } from "../src/lib/money";

/**
 * Full-stack integration suite. Requires a fresh isolated Compose backend built from the
 * current source and a live (non-demo) frontend dev server proxied to it.
 *
 *   FULLSTACK_LIVE=1 E2E_BASE_URL=http://127.0.0.1:5181 CREDS=/tmp/ug_creds_integration \
 *   BOOTSTRAP_TOKEN=... npx playwright test e2e/fullstack.spec.ts --project=e2e
 */

const LIVE = Boolean(process.env.FULLSTACK_LIVE);
const BOOTSTRAP = process.env.BOOTSTRAP_TOKEN ?? "integration-bootstrap-token-0123456789abcdef";
const RUN = Date.now().toString(36);
const ORG_ID = randomUUID();
const ORG_NAME = `E2E Org ${RUN}`;
const ADMIN_LOGIN = `owner-${RUN}`;
const ADMIN_PASSWORD = "integration-password-123";
const PLAN_PRO = `E2E Pro ${RUN}`;
const PLAN_BASIC = `E2E Basic ${RUN}`;
const CUSTOMER_A = `e2e-a-${RUN}`;
const CUSTOMER_B = `e2e-b-${RUN}`;
const CUSTOMER_C = `e2e-c-${RUN}`;
const PLAN_IDS: Record<string, string> = {};
let runtimeToken = "";
let seededState: Awaited<ReturnType<BrowserContext["storageState"]>> | null = null;

test.beforeAll(async ({ browser }) => {
  if (!LIVE) return;
  const c = creds();
  const context = await browser.newContext();
  const page = await context.newPage();
  await login(page, c.org!, c.login!, c.password!);
  seededState = await context.storageState();
  await context.close();
});

async function useSeededSession(page: Page) {
  if (!seededState) throw new Error("Seeded session was not initialized");
  await page.context().addCookies(seededState.cookies);
  await page.goto("/");
  await expect(page.locator("main#main")).toBeVisible();
}

function creds() {
  const path = process.env.CREDS;
  if (!path) throw new Error("CREDS file is required");
  return Object.fromEntries(
    readFileSync(path, "utf8")
      .split("\n")
      .filter(Boolean)
      .map((line) => line.split("=").map((v) => v.trim()) as [string, string]),
  );
}

function uuidv7(): string {
  const bytes = randomBytes(16);
  const ms = BigInt(Date.now());
  bytes[0] = Number((ms >> 40n) & 0xffn);
  bytes[1] = Number((ms >> 32n) & 0xffn);
  bytes[2] = Number((ms >> 24n) & 0xffn);
  bytes[3] = Number((ms >> 16n) & 0xffn);
  bytes[4] = Number((ms >> 8n) & 0xffn);
  bytes[5] = Number(ms & 0xffn);
  bytes[6] = ((bytes[6] ?? 0) & 0x0f) | 0x70;
  bytes[8] = ((bytes[8] ?? 0) & 0x3f) | 0x80;
  const hex = bytes.toString("hex");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

async function login(page: Page, org: string, login: string, password: string) {
  await page.goto("/login");
  await page.locator("#organization").fill(org);
  await page.locator("#login").fill(login);
  await page.locator("#password").fill(password);
  await page.getByRole("button", { name: /^sign in$/i }).click();
  await expect(page.locator("main#main")).toBeVisible();
}

async function csrf(page: Page): Promise<string> {
  const response = await page.request.get("/v1/auth/me");
  expect(response.status()).toBe(200);
  return (await response.json()).csrf as string;
}

function admissionBody(customer: string | undefined, boundNano: number, feature: string) {
  return {
    reservation_id: uuidv7(),
    logical_call_id: randomUUID(),
    tags: { project: "Research", feature },
    ...(customer ? { customer } : {}),
    bound_nano: boundNano,
    bound_quality: "provisional",
    provider: "google",
    api: "generate_content",
    model: "gemini-2.5-flash",
    lease_seconds: 60,
  };
}

function settlementFacts(rid: string, customer: string, feature: string) {
  const instance = rid.replace(/-/g, "");
  const intentId = uuidv7();
  const now = new Date().toISOString();
  const base = {
    v: 1,
    instance_id: instance,
    reservation_id: rid,
    occurred_at: now,
  };
  return [
    {
      ...base,
      event_id: uuidv7(),
      local_seq: 1,
      sequence: 1,
      kind: "attempt_intent",
      attempt_no: 1,
      intent_id: intentId,
    },
    {
      ...base,
      event_id: uuidv7(),
      local_seq: 2,
      sequence: 2,
      kind: "attempt_finished",
      attempt_no: 1,
      intent_id: intentId,
      outcome: "exact",
      usage: {
        provider: "google",
        api: "generate_content",
        model_requested: "gemini-2.5-flash",
        model: "gemini-2.5-flash",
        status: "complete",
        confirmed: { "input.text": 1000 },
        lower_bounds: {},
        estimated: {},
        unknown: [],
        attributes: {},
        requested: {},
        occurred_at: now,
        source: "response",
      },
    },
    {
      ...base,
      event_id: uuidv7(),
      local_seq: 3,
      sequence: 3,
      kind: "reservation_settled",
      attempts: 1,
      tags: { project: "Research", feature, customer },
    },
  ];
}

async function createKey(page: Page, reason: string, scopes: RegExp[]): Promise<{ token: string; keyId: string }> {
  await page.goto("/keys");
  await page.getByRole("button", { name: "Create key" }).click();
  const dialog = page.getByRole("dialog", { name: /Create API key/ });
  for (const scope of scopes) await dialog.getByRole("checkbox", { name: scope }).check();
  await dialog.getByLabel("Reason").fill(reason);
  await dialog.getByRole("button", { name: "Create key" }).click();
  const secret = page.getByRole("dialog", { name: /Copy your new key now/ });
  await expect(secret).toBeVisible();
  const token = (await secret.locator("code").innerText()).trim();
  await secret.getByRole("button", { name: "I have stored it" }).click();
  const keyId = token.split("_")[1]!;
  return { token, keyId };
}

async function createPlan(page: Page, name: string, day: string, week: string, month: string, reason: string) {
  await page.goto("/customers?view=registry");
  await page.getByRole("button", { name: "New plan" }).click();
  const dialog = page.getByRole("dialog", { name: "New subscription plan" });
  await dialog.locator("#ps-name").fill(name);
  await dialog.locator("#pl-day").fill(day);
  await dialog.locator("#pl-week").fill(week);
  await dialog.locator("#pl-month").fill(month);
  await dialog.locator("#ps-parent").selectOption({ label: "All projects" });
  await dialog.locator("#ps-reason").fill(reason);
  await dialog.getByRole("button", { name: "Create plan" }).click();
  await expect(page.getByText(new RegExp(`Plan ${name} created`))).toBeVisible();
  await expect(page.getByRole("heading", { name: "Plan templates" })).toBeVisible();
}

async function readPlans(page: Page): Promise<Record<string, string>> {
  const response = await page.request.get("/v1/records/plans?limit=500");
  expect(response.status()).toBe(200);
  const items = (await response.json()).items as { plan_id: string; name: string; valid_to: string | null }[];
  return Object.fromEntries(items.filter((p) => !p.valid_to).map((p) => [p.name, p.plan_id]));
}

function skipUnlessLive() {
  test.skip(!LIVE, "Set FULLSTACK_LIVE=1 with a fresh isolated backend to run full-stack tests");
}

test.describe.configure({ mode: "serial" });

test("first administrator setup, organization and project management", async ({ page }) => {
  skipUnlessLive();
  await page.goto("/setup");
  await page.locator("#s-token").fill(BOOTSTRAP);
  await page.locator("#s-org").fill(ORG_ID);
  await page.locator("#s-org-name").fill(ORG_NAME);
  await page.locator("#s-login").fill(ADMIN_LOGIN);
  await page.locator("#s-pw").fill(ADMIN_PASSWORD);
  await page.getByRole("button", { name: "Create administrator" }).click();
  await expect(page.getByText(/Administrator created/)).toBeVisible();
  await page.getByRole("link", { name: "sign in now" }).click();
  await login(page, ORG_ID, ADMIN_LOGIN, ADMIN_PASSWORD);
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();

  // A fresh tenant is isolated from the seeded organizations.
  await page.goto("/requests");
  await expect(page.getByRole("cell", { name: "No requests recorded yet." })).toBeVisible();

  // Organization rename via settings.
  await page.goto("/settings");
  await page.locator("#o-n").fill(`${ORG_NAME} Renamed`);
  await page.locator("#o-r").fill("E2E organization rename");
  await page.getByRole("button", { name: "Rename", exact: true }).click();
  await expect(page.getByText("Organization renamed")).toBeVisible();
  const orgs = await page.request.get("/v1/records/organizations");
  expect((await orgs.json()).items[0].name).toBe(`${ORG_NAME} Renamed`);

  // Project management: create a project-scoped budget node.
  await page.goto("/projects");
  await page.getByRole("button", { name: "New project" }).click();
  const dialog = page.getByRole("dialog", { name: "New project budget" });
  await dialog.locator("#np-name").fill(`E2E Project ${RUN}`);
  await dialog.locator("#np-limit").fill("12.50");
  await dialog.locator("#np-reason").fill("E2E project creation");
  await dialog.getByRole("button", { name: "Create project" }).click();
  await expect(page.getByText("Project budget created")).toBeVisible();
  await page.goto("/budgets");
  await expect(page.getByRole("row", { name: new RegExp(`E2E Project ${RUN}`) })).toBeVisible();
});

test("API key creation, rotation, revocation and persisted permissions", async ({ page }) => {
  skipUnlessLive();
  await useSeededSession(page);

  // Runtime key kept for admission/ingest/read API workflows.
  const runtime = await createKey(page, `E2E runtime ${RUN}`, [/^Admit/, /^Ingest/, /^Read/]);
  runtimeToken = runtime.token;
  expect(runtimeToken).toMatch(/^ugk_/);

  // Browser-session issuance and atomic rotation.
  const first = await createKey(page, `E2E rotate source ${RUN}`, [/^Read/]);
  await page.goto("/keys");
  const row = page.getByRole("row").filter({ hasText: first.keyId });
  await row.getByRole("button", { name: "Rotate" }).click();
  const rotate = page.getByRole("dialog", { name: new RegExp(`Rotate ${first.keyId}`) });
  await rotate.getByLabel("Reason").fill("E2E rotation");
  await rotate.getByRole("button", { name: "Issue replacement" }).click();
  const secret = page.getByRole("dialog", { name: /Copy your new key now/ });
  const rotatedToken = (await secret.locator("code").innerText()).trim();
  const rotatedId = rotatedToken.split("_")[1]!;
  await expect(secret.getByText(/revoked atomically/)).toBeVisible();
  await secret.getByRole("button", { name: "I have stored it" }).click();
  expect(rotatedToken).not.toBe(first.token);

  // Old key is revoked immediately; new key authenticates.
  const oldRead = await page.request.get(`/v1/admissions/${uuidv7()}`, { headers: { Authorization: `Bearer ${first.token}` } });
  expect(oldRead.status()).toBe(401);
  const newRead = await page.request.get(`/v1/admissions/${uuidv7()}`, { headers: { Authorization: `Bearer ${rotatedToken}` } });
  expect(newRead.status()).toBe(404);

  // Revoke via UI and confirm persisted revocation.
  const newRow = page.getByRole("row").filter({ hasText: rotatedId });
  await newRow.getByRole("button", { name: "Revoke" }).click();
  const revoke = page.getByRole("dialog", { name: new RegExp(`Revoke ${rotatedId}`) });
  await revoke.locator("#rv-r").fill("E2E revoke");
  await revoke.locator("#rv-c").fill(rotatedId);
  await revoke.getByRole("button", { name: "Revoke key" }).click();
  await expect(page.getByText("Key revoked")).toBeVisible();
  const revokedRead = await page.request.get(`/v1/admissions/${uuidv7()}`, { headers: { Authorization: `Bearer ${rotatedToken}` } });
  expect(revokedRead.status()).toBe(401);

  // CSRF is enforced for browser mutations.
  const bad = await page.request.post("/v1/manage/credentials", { data: { version: 0, reason: "no csrf", scopes: ["read"] } });
  expect(bad.status()).toBe(403);
});

test("subscription plans, bulk customers, overrides, suspension and plan transitions", async ({ page }) => {
  skipUnlessLive();
  await useSeededSession(page);

  await createPlan(page, PLAN_PRO, "0.40", "2.00", "5.00", "E2E Pro plan");
  await createPlan(page, PLAN_BASIC, "0.20", "1.00", "3.00", "E2E Basic plan");
  const plans = await readPlans(page);
  PLAN_IDS[PLAN_PRO] = plans[PLAN_PRO]!;
  PLAN_IDS[PLAN_BASIC] = plans[PLAN_BASIC]!;

  // Bulk import two customer identities.
  await page.getByRole("button", { name: "Bulk import" }).click();
  const bulk = page.getByRole("dialog", { name: "Bulk import customers" });
  await bulk.locator("#bi-plan").selectOption({ label: `${PLAN_PRO} v1` });
  await bulk.getByLabel("External customer identifiers").fill(`${CUSTOMER_A}\n${CUSTOMER_B}`);
  await bulk.getByLabel("Reason").fill("E2E customer import");
  await bulk.getByRole("button", { name: /Import 2 identities/ }).click();
  await expect(page.getByText(/Imported 2 customer identities/)).toBeVisible();

  // Individual override + suspension + reactivation.
  await page.getByLabel("Search customers").fill(CUSTOMER_A);
  await page.getByRole("button", { name: new RegExp(CUSTOMER_A) }).click();
  await expect(page.getByRole("heading", { name: new RegExp(CUSTOMER_A) })).toBeVisible();
  await page.getByRole("button", { name: /^Edit$/ }).last().click();
  const edit = page.getByRole("dialog", { name: new RegExp(`Edit customer.*${CUSTOMER_A}`) });
  await edit.locator("#cu-day").fill("0.80");
  await edit.getByLabel("Reason").fill("Individual customer day override");
  await edit.getByRole("button", { name: "Save customer" }).click();
  await expect(page.getByText(new RegExp(`Customer ${CUSTOMER_A} updated`))).toBeVisible();
  await page.getByRole("button", { name: "Suspend", exact: true }).click();
  const suspend = page.getByRole("dialog", { name: new RegExp(`Suspend ${CUSTOMER_A}`) });
  await suspend.getByLabel("Reason").fill("E2E suspension");
  await suspend.getByRole("button", { name: "Suspend", exact: true }).click();
  await expect(page.getByText("Customer suspended")).toBeVisible();
  const detailApi = await page.request.get(`/v1/manage/customers/${CUSTOMER_A}`);
  expect((await detailApi.json()).customer.status).toBe("suspended");
  await page.getByRole("button", { name: "Reactivate", exact: true }).click();
  const resume = page.getByRole("dialog", { name: new RegExp(`Reactivate ${CUSTOMER_A}`) });
  await resume.getByLabel("Reason").fill("E2E reactivation");
  await resume.getByRole("button", { name: "Reactivate", exact: true }).click();
  await expect(page.getByText("Customer reactivated")).toBeVisible();

  // Upgrade/downgrade through the plan selector.
  await page.getByRole("button", { name: /^Edit$/ }).last().click();
  const editPlan = page.getByRole("dialog", { name: new RegExp(`Edit customer.*${CUSTOMER_A}`) });
  await editPlan.locator("#cu-plan").selectOption({ label: `${PLAN_BASIC} v1` });
  await editPlan.getByLabel("Reason").fill("E2E plan downgrade");
  await editPlan.getByRole("button", { name: "Save customer" }).click();
  await expect(page.getByText(new RegExp(`Customer ${CUSTOMER_A} updated`))).toBeVisible();
  const after = await page.request.get(`/v1/manage/customers/${CUSTOMER_A}`);
  expect((await after.json()).customer.plan_id).toBe(PLAN_IDS[PLAN_BASIC]);
  await expect(page.getByText(`${PLAN_BASIC} v1`)).toBeVisible();
});

test("per-customer enforcement, concurrency, settlement, ledger and CSV analytics", async ({ page }) => {
  skipUnlessLive();
  await useSeededSession(page);
  const auth = { Authorization: `Bearer ${runtimeToken}` };

  // Suspended customers are denied; resume B stays active and enforces its plan day limit.
  await page.goto("/customers?view=registry");
  await page.getByLabel("Search customers").fill(CUSTOMER_A);
  await page.getByRole("button", { name: new RegExp(CUSTOMER_A) }).click();
  await page.getByRole("button", { name: "Suspend", exact: true }).click();
  await page.getByRole("dialog", { name: new RegExp(`Suspend ${CUSTOMER_A}`) }).getByLabel("Reason").fill("Temporarily suspended for enforcement test");
  await page.getByRole("dialog", { name: new RegExp(`Suspend ${CUSTOMER_A}`) }).getByRole("button", { name: "Suspend", exact: true }).click();
  await expect(page.getByText("Customer suspended")).toBeVisible();
  const suspendedAdmission = await page.request.post("/v1/admissions", { headers: auth, data: admissionBody(CUSTOMER_A, 50_000_000, "e2e-enforce") });
  expect(suspendedAdmission.status()).toBe(200);
  expect((await suspendedAdmission.json()).decision).toBe("denied");
  expect((await suspendedAdmission.json()).denied_reason).toBe("suspended");
  await page.getByRole("button", { name: "Reactivate", exact: true }).click();
  await page.getByRole("dialog", { name: new RegExp(`Reactivate ${CUSTOMER_A}`) }).getByLabel("Reason").fill("Reactivation for enforcement test");
  await page.getByRole("dialog", { name: new RegExp(`Reactivate ${CUSTOMER_A}`) }).getByRole("button", { name: "Reactivate", exact: true }).click();
  await expect(page.getByText("Customer reactivated")).toBeVisible();

  // Customer A has day override 0.80 USD: 2 x 0.40 admitted, third denied.
  const first = await page.request.post("/v1/admissions", { headers: auth, data: admissionBody(CUSTOMER_A, 400_000_000, "e2e-enforce") });
  const second = await page.request.post("/v1/admissions", { headers: auth, data: admissionBody(CUSTOMER_A, 400_000_000, "e2e-enforce") });
  const third = await page.request.post("/v1/admissions", { headers: auth, data: admissionBody(CUSTOMER_A, 400_000_000, "e2e-enforce") });
  expect((await first.json()).decision).toBe("admitted");
  expect((await second.json()).decision).toBe("admitted");
  expect((await third.json()).decision).toBe("denied");

  // Concurrent requests for independent customer B (plan day limit 0.40 USD): exactly four admitted.
  const concurrent = await Promise.all(
    Array.from({ length: 10 }, () => page.request.post("/v1/admissions", { headers: auth, data: admissionBody(CUSTOMER_B, 100_000_000, "e2e-concurrent") })),
  );
  const decisions = await Promise.all(concurrent.map(async (r) => (await r.json()).decision as string));
  expect(decisions.filter((d) => d === "admitted")).toHaveLength(4);
  expect(decisions.filter((d) => d === "denied")).toHaveLength(6);

  // Settle one admitted reservation with real provider-format usage facts and wait for the poster.
  const admitted = await first.json();
  const rid = admitted.reservation_id as string;
  const facts = settlementFacts(rid, CUSTOMER_A, "e2e-enforce");
  const ingest = await page.request.post("/v1/ingest", { headers: auth, data: facts });
  expect(ingest.status()).toBe(200);
  let detailState = "";
  for (let i = 0; i < 40 && detailState !== "SETTLED_EXACT"; i++) {
    const d = await page.request.get(`/v1/requests/${rid}`);
    if (d.status() === 200) detailState = (await d.json()).request.state;
    if (detailState !== "SETTLED_EXACT") await page.waitForTimeout(250);
  }
  expect(detailState).toBe("SETTLED_EXACT");
  const detail = await (await page.request.get(`/v1/requests/${rid}`)).json();
  const budgetLeg = detail.postings.find((p: { account_kind?: string }) => p.account_kind === "budget_spend");
  expect(budgetLeg).toBeTruthy();
  expect(BigInt(budgetLeg.amount_nano)).toBeGreaterThan(0n);

  // Request investigation UI shows the settled request, balanced journals and label kinds.
  await page.goto(`/requests?q=${rid}`);
  const row = page.getByRole("table", { name: "Requests" }).getByRole("row").filter({ hasText: "Settled" }).first();
  await expect(row).toBeVisible();
  await row.click();
  const sheet = page.getByRole("dialog");
  await expect(sheet.getByText("Lifecycle (recorded evidence)")).toBeVisible();
  await expect(sheet.getByText("Balanced").first()).toBeVisible();
  await expect(sheet.getByText(/Budget spend/)).toBeVisible();
  await page.keyboard.press("Escape");

  // Combined structured filters (state + provider) return the settled request server-side.
  await page.goto("/requests?state=SETTLED_EXACT&provider=google");
  await expect(page.getByRole("region", { name: "Active filters" }).getByText("State:")).toBeVisible();
  await expect(page.getByRole("table", { name: "Requests" }).getByRole("row").filter({ hasText: "Settled" }).first()).toBeVisible();

  // Health screen renders database timing and live worker heartbeats from the backend.
  await page.goto("/health");
  await expect(page.getByText("Admission DB latency")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Worker heartbeats" })).toBeVisible();
  await expect(page.getByText("settlement", { exact: true })).toBeVisible();

  // Budget change with an outstanding reservation: preview warns and the existing hold survives.
  await page.goto("/budgets");
  await page.getByRole("row", { name: /All projects/ }).first().click();
  await page.getByRole("button", { name: "New budget" }).click();
  const create = page.getByRole("dialog", { name: /New budget/ });
  await create.locator("#c-name").fill(`E2E Hold Budget ${RUN}`);
  await create.locator("#c-limit").fill("10.00");
  await create.locator("#c-win").selectOption("lifetime");
  await create.locator("#c-sk").selectOption("feature");
  await create.locator("#c-sv").fill(`e2e-budget-${RUN}`);
  await create.locator("#c-r").fill("Budget with outstanding hold");
  await create.getByRole("button", { name: "Create budget" }).click();
  await expect(page.getByText(new RegExp(`Budget “E2E Hold Budget ${RUN}” created`))).toBeVisible();
  // A fresh customer with generous window overrides provides headroom for the hold; customer B's
  // day plan stays exhausted from the concurrency check above.
  const csrfToken = await csrf(page);
  const createCustomer = await page.request.put(`/v1/manage/customers/${encodeURIComponent(CUSTOMER_C)}`, {
    headers: { "X-CSRF-Token": csrfToken },
    data: {
      version: 0,
      reason: "E2E hold customer",
      plan: PLAN_IDS[PLAN_PRO],
      timezone: null,
      overrides: { day: 10_000_000_000, week: 20_000_000_000, month: 30_000_000_000 },
      suspended: false,
    },
  });
  expect(createCustomer.status()).toBe(200);
  const hold = await page.request.post("/v1/admissions", { headers: auth, data: admissionBody(CUSTOMER_C, 5_000_000_000, `e2e-budget-${RUN}`) });
  if (!hold.ok()) throw new Error(`Hold admission failed ${hold.status()}: ${await hold.text()}`);
  const holdResult = await hold.json();
  expect(holdResult.decision).toBe("admitted");
  await page.getByRole("row", { name: new RegExp(`E2E Hold Budget ${RUN}`) }).click();
  await page.getByRole("button", { name: "Edit limit" }).click();
  const edit = page.getByRole("dialog", { name: new RegExp(`Edit E2E Hold Budget ${RUN} limit`) });
  await edit.locator("#b-limit").fill("4.00");
  await edit.locator("#b-reason").fill("Reduce below outstanding commitment");
  await edit.getByRole("button", { name: "Review change" }).click();
  await expect(edit.getByText(/new limit is below what is already committed/i)).toBeVisible();
  await edit.getByRole("button", { name: "Confirm and apply" }).click();
  await expect(page.getByText(new RegExp(`E2E Hold Budget ${RUN} updated`))).toBeVisible();
  const heldView = await page.request.get(`/v1/admissions/${holdResult.reservation_id}`, { headers: { Authorization: `Bearer ${runtimeToken}` } });
  expect(heldView.status()).toBe(200);
  expect((await heldView.json()).state).toBe("HELD");

  // Analytics + CSV export.
  await page.goto("/analytics");
  await expect(page.getByRole("heading", { level: 1, name: "Analytics" })).toBeVisible();
  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export CSV" }).click();
  const download = await downloadPromise;
  const csvPath = await download.path();
  expect(csvPath).not.toBeNull();
  const csv = readFileSync(csvPath!, "utf8");
  expect(csv.startsWith("group,confirmed_nano,provisional_nano,units")).toBe(true);
  expect(csv.split("\n").length).toBeGreaterThan(1);

  // Dashboard displayed totals match the server analytics contract.
  const range = { start: new Date(Date.now() - 30 * 86_400_000).toISOString(), end: new Date(Date.now() + 86_400_000).toISOString(), timezone: "UTC", group: "day" };
  const overviewResponse = await page.request.post("/v1/analytics/overview", { headers: { "X-CSRF-Token": csrfToken }, data: range });
  expect(overviewResponse.status()).toBe(200);
  const overview = await overviewResponse.json();
  const expected = formatUsd(BigInt(overview.current.confirmed_nano), { digits: 2 });
  await page.goto("/");
  await expect(page.getByText(expected, { exact: false }).first()).toBeVisible();
});

test("reconciliation import, alerts, pricing, agent proposals and scoped viewer permissions", async ({ page, browser }) => {
  skipUnlessLive();
  const c = creds();
  await useSeededSession(page);

  // Reconciliation import workflow persisted.
  await page.goto("/reconciliation");
  await expect(page.getByRole("heading", { level: 1, name: "Reconciliation" })).toBeVisible();
  await page.getByRole("button", { name: "Import billing evidence" }).click();
  const recon = page.getByRole("dialog", { name: "Import billing evidence" });
  await recon.locator("#im-d").fill("2025-01-01");
  await recon.locator("#im-r").fill(`e2e-${RUN}`);
  await recon.getByLabel("Line 1 source id").fill("e2e-line");
  await recon.getByLabel("Line 1 amount (USD)").fill("0");
  await recon.locator("#im-reason").fill("E2E reconciliation import");
  await recon.getByRole("button", { name: "Reconcile" }).click();
  await expect(page.getByText("Billing evidence recorded")).toBeVisible();
  const recons = await (await page.request.get("/v1/records/settings?q=2025-01-01&limit=20")).json();
  expect((recons.items as { target: string }[]).some((r) => r.target === "google/2025-01-01")).toBe(true);

  // Alerts diagnostics and acknowledgement/resolution persist.
  await page.goto("/alerts");
  await expect(page.getByText("Delivery diagnostics")).toBeVisible();
  await expect(page.getByText("Failed attempts")).toBeVisible();
  const alertButton = page.getByRole("button", { name: /Billing discrepancy/ }).first();
  if (await alertButton.isVisible().catch(() => false)) {
    await alertButton.click();
    const resolve = page.getByRole("button", { name: "Resolve", exact: true });
    if (await resolve.isVisible().catch(() => false)) {
      await resolve.click();
      const dialog = page.getByRole("dialog");
      await dialog.getByLabel("Reason").fill("E2E alert resolution");
      await dialog.getByRole("button", { name: "Resolve", exact: true }).click();
      await expect(page.getByText("Alert resolved")).toBeVisible();
    }
  }

  // Pricing page renders active catalog and historical rules.
  await page.goto("/pricing");
  await expect(page.getByRole("heading", { level: 1, name: "Pricing" })).toBeVisible();
  await expect(page.getByText(/Active/)).toBeVisible();
  await page.getByRole("button", { name: "Include history" }).click();
  await expect(page.getByRole("table")).toBeVisible();

  // Agent workspace shows the metered-planner status honestly, supports Arabic suggestions,
  // and can prepare + approve a real server proposal without model inference.
  const budgetsBefore = await (await page.request.get("/v1/records/budgets?limit=500")).json();
  const rootBefore = (budgetsBefore.items as { node_id: string; parent_id: string | null; limit_nano: string; valid_to: string | null }[]).find((n) => n.parent_id === null && n.valid_to === null)!;
  await page.goto("/agent");
  await expect(page.getByRole("heading", { level: 1, name: /investigation/i })).toBeVisible();
  await expect(page.getByRole("button", { name: "ليش ارتفعت الفاتورة مبارح؟" })).toBeVisible();
  await page.getByRole("button", { name: "Prepare proposal" }).click();
  const proposal = page.getByRole("dialog", { name: "Prepare a management proposal" });
  await proposal.locator("#pp-node").selectOption({ label: "All projects" });
  await proposal.locator("#pp-pct").fill("1");
  await proposal.locator("#pp-reason").fill("E2E agent proposal approval");
  await proposal.getByRole("button", { name: "Preview change" }).click();
  const card = proposal.getByRole("group", { name: "Proposed budget change" });
  await expect(card).toBeVisible();
  await card.getByRole("button", { name: "Approve change" }).click();
  await expect(card.getByText(/Applied by the server/)).toBeVisible();
  await page.keyboard.press("Escape");
  const budgetsAfter = await (await page.request.get("/v1/records/budgets?limit=500")).json();
  const rootAfter = (budgetsAfter.items as { node_id: string; limit_nano: string; valid_to: string | null }[]).find((n) => n.node_id === rootBefore.node_id && n.valid_to === null)!;
  expect(BigInt(rootAfter.limit_nano)).toBe((BigInt(rootBefore.limit_nano) * 101n) / 100n);

  // Team management + scoped viewer: admin-only navigation is hidden and subtree reads are limited.
  const viewerLogin = `viewer-${RUN}`;
  const viewerPassword = "viewer-password-123";
  await page.goto("/team");
  await page.getByRole("button", { name: "Add user" }).click();
  const userDialog = page.getByRole("dialog", { name: "Add user" });
  await userDialog.locator("#u-l").fill(viewerLogin);
  await userDialog.locator("#u-r").selectOption("viewer");
  await userDialog.locator("#u-s").selectOption({ label: "All projects" });
  await userDialog.locator("#u-p").fill(viewerPassword);
  await userDialog.locator("#u-why").fill("E2E scoped viewer");
  await userDialog.getByRole("button", { name: "Save" }).click();
  await expect(page.getByText("User added")).toBeVisible();

  const origin = new URL(page.url()).origin;
  const viewerContext = await browser.newContext({ baseURL: origin, viewport: { width: 1280, height: 900 } });
  const viewer = await viewerContext.newPage();
  await login(viewer, c.org!, viewerLogin, viewerPassword);
  const nav = viewer.getByRole("navigation", { name: "Main navigation" });
  await expect(nav.getByRole("link", { name: "Budgets" })).toBeVisible();
  await expect(nav.getByRole("link", { name: "API Keys" })).toHaveCount(0);
  await expect(nav.getByRole("link", { name: "Team & Access" })).toHaveCount(0);
  await viewer.goto("/keys");
  await expect(viewer.getByText(/Insufficient scope/i)).toBeVisible();
  await viewer.goto("/budgets");
  await expect(viewer.getByText("All projects").first()).toBeVisible();
  await viewerContext.close();

  // English/Arabic agent experience is present in the dedicated workspace.
  await page.goto("/agent");
  await expect(page.getByText("English")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "قديش صرفنا اليوم؟" })).toBeVisible();
});
