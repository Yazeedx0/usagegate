import { expect, test } from "@playwright/test";
import { ROUTES, signIn, trackErrors } from "./helpers";

test("every page renders without runtime errors", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  for (const r of ROUTES) {
    await page.goto(r.path);
    await expect(page.getByRole("heading", { level: 1, name: r.heading }).first()).toBeVisible();
    await page.waitForLoadState("networkidle");
  }
  expect(errors).toEqual([]);
});

test("demo build is labelled as demo", async ({ page }) => {
  await signIn(page);
  await expect(page.getByText(/^demo data$/i).first()).toBeVisible();
});
