import { expect, test } from "@playwright/test";
import { signIn, trackErrors } from "./helpers";

test("customer plans, overrides and lazy bulk import work end to end", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.goto("/customers");
  await page.getByRole("link", { name: /manage customers/i }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Customers" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Plan templates" })).toBeVisible();
  await expect(page.getByText("Starter").first()).toBeVisible();
  await expect(page.getByText("Pro").first()).toBeVisible();

  await page.getByLabel("Search customers").fill("acme");
  await page.getByRole("button", { name: /acme-edu/ }).click();
  await expect(page.getByText("Materialized customer budgets")).toBeVisible();
  await expect(page.getByText("Usage history")).toBeVisible();
  await expect(page.getByText("Configuration history")).toBeVisible();

  await page.getByRole("button", { name: /^Edit$/ }).last().click();
  const editDialog = page.getByRole("dialog", { name: /Edit customer/ });
  await expect(editDialog).toBeVisible();
  await editDialog.getByLabel(/Reason/).fill("Increase allowance for grading launch");
  await editDialog.getByLabel(/Day override/).fill("75");
  await editDialog.getByRole("button", { name: "Save customer" }).click();
  await expect(page.getByText(/Customer acme-edu updated/)).toBeVisible();

  await page.getByRole("button", { name: "Bulk import" }).click();
  const bulkDialog = page.getByRole("dialog", { name: "Bulk import customers" });
  await bulkDialog.getByLabel("External customer identifiers").fill("bulk-a\nbulk-b\nbulk-c");
  await bulkDialog.getByLabel(/Reason/).fill("Import from CRM");
  await bulkDialog.getByRole("button", { name: /Import 3 identities/ }).click();
  await expect(page.getByText(/Imported 3 customer identities/)).toBeVisible();
  await page.getByLabel("Search customers").fill("bulk-a");
  await expect(page.getByText("bulk-a").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("notification diagnostics and redrive expose failures honestly", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.goto("/alerts");
  await expect(page.getByText("Delivery diagnostics")).toBeVisible();
  await expect(page.getByText("Failed attempts")).toBeVisible();
  await page.getByText("discrepancy").first().click();
  await expect(page.getByText("Delivery attempts")).toBeVisible();
  const redrive = page.getByRole("button", { name: "Redrive" }).first();
  await redrive.click();
  await page.getByLabel(/Reason/).fill("Retry after webhook endpoint recovered");
  await page.getByRole("button", { name: "Queue redrive" }).click();
  await expect(page.getByText("Redrive queued")).toBeVisible();
  expect(errors).toEqual([]);
});

test("request investigation records E2 client estimate without changing confirmed charge", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.goto("/requests");
  await page.getByLabel("Search field").selectOption("state");
  await page.getByLabel("State filter").selectOption("PARTIAL");
  const table = page.getByRole("table", { name: "Requests" });
  await expect(table.getByText("Partial").first()).toBeVisible();
  await table.getByRole("row").filter({ hasText: "Partial" }).first().click();
  const sheet = page.getByRole("dialog");
  await expect(sheet.getByText("Client estimate evidence · E2")).toBeVisible();
  const summary = sheet.locator("section").first();
  const confirmedBefore = await summary.innerText();
  await sheet.getByRole("button", { name: "Record estimate" }).click();
  await page.getByLabel("Estimated cost (USD)").fill("12.50");
  await page.getByLabel("Source").fill("invoice-comparison");
  await page.getByLabel(/Reason/).fill("Client-side estimate for comparison");
  await page.getByRole("button", { name: "Record evidence" }).click();
  await expect(page.getByText("E2 estimate recorded")).toBeVisible();
  // The demo may already hold an estimate for this request, so the new one has its own source.
  await expect(sheet.getByText("invoice-comparison")).toHaveCount(1);
  await expect(summary.innerText()).resolves.toBe(confirmedBefore);
  expect(errors).toEqual([]);
});

test("active budget window change keeps old commitments and shows versions", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.goto("/budgets");
  await page.getByRole("row", { name: /AI Tutor/ }).first().click();
  await expect(page.getByText("Configuration history")).toBeVisible();
  await page.getByRole("button", { name: "Change window" }).click();
  await expect(page.getByText(/Existing counters, holds and escrow leases remain intact/i)).toBeVisible();
  await page.locator("#cw-w").selectOption("week");
  await page.getByLabel(/Reason/).fill("Align billing with weekly close");
  await page.getByRole("dialog", { name: /Change window/ }).getByRole("button", { name: "Change window" }).click();
  await expect(page.getByText(/Window changed/)).toBeVisible();
  expect(errors).toEqual([]);
});
