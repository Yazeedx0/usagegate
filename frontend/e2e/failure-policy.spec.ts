import { expect, test } from "@playwright/test";
import { signIn, trackErrors } from "./helpers";

test("failure policy: fail open needs an acknowledgement and states that exposure is unbounded", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.goto("/budgets");
  await expect(page.getByTestId("failure-policy")).toBeVisible();
  await expect(page.getByTestId("failure-policy")).toContainText(/Exposure/);

  // The root has no ancestors, so fail open is allowed there once the exposure is acknowledged.
  const rows = page.getByRole("treegrid", { name: "Budgets" }).getByRole("row");
  await rows.nth(1).click();
  await page.getByRole("button", { name: "Failure policy" }).click();
  const dialog = page.getByRole("dialog", { name: /Failure policy/ });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("region", { name: "Exposure preview" })).toBeVisible();

  const open = dialog.getByRole("radio", { name: /Fail open/ });
  await expect(open).toBeEnabled();
  await open.check();
  await expect(dialog.getByText(/No finite exposure bound exists/).first()).toBeVisible();
  await dialog.getByLabel(/Reason/).fill("Batch jobs may continue in an outage");
  const save = dialog.getByRole("button", { name: "Allow unenforced spending" });
  await expect(save).toBeDisabled();
  await dialog.getByRole("checkbox", { name: /no finite exposure bound/i }).check();
  await expect(save).toBeEnabled();
  await save.click();
  await expect(page.getByText("Failure policy saved")).toBeVisible();
  // The budget now shows the danger state and the leases page repeats the warning.
  await expect(page.getByTestId("failure-policy")).toContainText("no exposure bound");
  // In-app navigation: a reload would discard the demo's in-memory changes.
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Client Leases" }).click();
  await expect(page.getByTestId("fail-open-warning")).toContainText(/No finite exposure bound exists/);
  expect(errors).toEqual([]);
});

test("client lease policy takes exact terms and the lease list separates held and uncertain money", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.goto("/budgets");
  const rows = page.getByRole("treegrid", { name: "Budgets" }).getByRole("row");
  await rows.nth(3).click();
  await page.getByRole("button", { name: "Failure policy" }).click();
  const dialog = page.getByRole("dialog", { name: /Failure policy/ });
  await dialog.getByRole("radio", { name: /Client lease/ }).check();
  await dialog.getByLabel("Lease amount (USD)").fill("12.5");
  await dialog.getByLabel("Lifetime (seconds)").fill("10");
  await expect(dialog.getByRole("alert")).toContainText(/between 30 and 86400/);
  await dialog.getByLabel("Lifetime (seconds)").fill("600");
  await dialog.getByLabel(/Reason/).fill("Allow short outages");
  await dialog.getByRole("button", { name: "Save policy" }).click();
  await expect(page.getByText("Failure policy saved")).toBeVisible();

  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Client Leases" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Client leases" })).toBeVisible();
  const table = page.getByRole("table", { name: "Client leases" });
  await expect(table.getByText("Reclaimed, uncertain")).toBeVisible();
  await expect(table.getByText("Active").first()).toBeVisible();
  await expect(page.getByText("Budgets with a non-default policy")).toBeVisible();
  expect(errors).toEqual([]);
});

test("an archived request says where its detail went", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  // The demo archives finished requests older than 80 days (ADR-0024 models moving, not deleting).
  const day = 86_400_000;
  const from = new Date(Date.now() - 86 * day).toISOString();
  const to = new Date(Date.now() - 83 * day).toISOString();
  await page.goto(`/requests?state=SETTLED_EXACT&from=${from}&to=${to}`);
  const table = page.getByRole("table", { name: "Requests" });
  await table.getByText("Settled").first().waitFor();
  await table.getByRole("row").filter({ hasText: "Settled" }).first().click();
  await expect(page.getByTestId("archived-banner")).toBeVisible();
  await expect(page.getByTestId("archived-banner")).toContainText(/identity, amounts and ledger entries are unchanged/);
  expect(errors).toEqual([]);
});
