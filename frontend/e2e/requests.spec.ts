import { expect, test } from "@playwright/test";
import { signIn, trackErrors } from "./helpers";

test("request detail shows recorded lifecycle and balanced journals, never prompts", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Requests" }).click();
  const table = page.getByRole("table", { name: "Requests" });
  await page.getByLabel("Search field").selectOption("state");
  await page.getByLabel("State filter").selectOption("SETTLED_EXACT");
  await expect(page).toHaveURL(/state=SETTLED_EXACT/);
  await table.getByText("Settled").first().waitFor();
  await table.getByRole("row").filter({ hasText: "Settled" }).first().click();
  const sheet = page.getByRole("dialog");
  await expect(sheet.getByText("Lifecycle (recorded evidence)")).toBeVisible();
  await expect(sheet.getByText("Balanced").first()).toBeVisible();
  await expect(sheet.getByText("Unbalanced")).toHaveCount(0);
  await expect(sheet.getByText(/prompts and completions are never stored/i)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page).not.toHaveURL(/id=/);
  expect(errors).toEqual([]);
});

test("denied requests explain the binding budget and are not billable", async ({ page }) => {
  await signIn(page);
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Requests" }).click();
  await page.getByLabel("Search field").selectOption("state");
  await page.getByLabel("State filter").selectOption("DENIED");
  const table = page.getByRole("table", { name: "Requests" });
  await table.getByText("Denied").first().waitFor();
  await table.getByRole("row").filter({ hasText: "Denied" }).first().click();
  await expect(page.getByRole("dialog").getByText(/no provider call was made/i)).toBeVisible();
});
