import { expect, test } from "@playwright/test";
import { signIn, trackErrors } from "./helpers";

test("request investigation uses server filters, cursors, sorting, export and saved views", async ({ page }) => {
  test.setTimeout(60_000);
  const errors = trackErrors(page);
  await signIn(page);
  await page.goto("/requests");
  const table = page.getByRole("table", { name: "Requests" });
  await table.getByRole("row").nth(1).waitFor();
  const firstModel = await table.getByRole("row").nth(1).locator("td").nth(3).textContent();
  await page.getByRole("button", { name: "Next", exact: true }).click();
  await expect(page).toHaveURL(/cursor=/);
  await expect(table.getByRole("row").nth(1).locator("td").nth(3)).not.toHaveText(firstModel ?? "");
  await page.getByRole("button", { name: "Previous", exact: true }).click();
  await expect(page).not.toHaveURL(/cursor=/);
  await table.getByRole("button", { name: "Charged", exact: true }).click();
  await expect(page).toHaveURL(/sort=charged_nano/);

  await page.getByLabel("Search field").selectOption("state");
  await expect(page).toHaveURL(/state=DENIED/);
  page.once("dialog", (dialog) => dialog.accept("Denied investigations"));
  await page.getByRole("button", { name: "Views", exact: true }).click();
  await page.getByRole("menuitem", { name: "Save current filters…" }).click();
  await expect(page.getByText("View saved to this organization")).toBeVisible();
  await page.getByRole("button", { name: "Clear all", exact: true }).click();
  await expect(page).not.toHaveURL(/state=/);
  await page.getByRole("button", { name: "Views", exact: true }).click();
  await page.getByRole("menuitem", { name: "Denied investigations" }).click();
  await expect(page).toHaveURL(/state=DENIED/);

  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export CSV", exact: true }).click();
  expect((await download).suggestedFilename()).toBe("usagegate-requests.csv");
  expect(errors).toEqual([]);
});

test("command palette finds organization customers and Arabic mode applies RTL", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.getByRole("button", { name: "Open command palette" }).click();
  await page.getByPlaceholder("Search pages, actions, or paste a request ID…").fill("acme");
  const result = page.getByRole("option").filter({ hasText: "acme-edu" }).first();
  await result.waitFor();
  await result.click();
  await expect(page).toHaveURL(/\/customers\?name=acme-edu/);
  await page.getByRole("button", { name: "Switch to Arabic" }).click();
  await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
  await expect(page.locator("html")).toHaveAttribute("lang", "ar");
  await page.setViewportSize({ width: 375, height: 900 });
  await page.goto("/requests");
  // The console now ships Arabic copy, so the page title is translated, not just mirrored.
  await page.getByRole("heading", { name: "الطلبات", level: 1 }).waitFor();
  const overflow = await page.locator("html").evaluate((element) => element.scrollWidth > element.clientWidth);
  expect(overflow).toBe(false);
  expect(errors).toEqual([]);
});
