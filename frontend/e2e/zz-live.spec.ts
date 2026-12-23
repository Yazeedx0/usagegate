import { expect, test } from "@playwright/test";
import { readFileSync } from "node:fs";
import { ROUTES, capture } from "./helpers";

const creds = process.env.CREDS
  ? Object.fromEntries(readFileSync(process.env.CREDS, "utf8").split("\n").filter(Boolean).map((l) => l.split("=").map((x) => x.trim()) as [string, string]))
  : null;

test("live backend: sign in and visit every page", async ({ page }) => {
  test.skip(!creds, "Set CREDS to a credentials file to exercise a live backend");
  test.setTimeout(240_000);
  const errors: string[] = [];
  const failures: string[] = [];
  page.on("pageerror", (e) => errors.push(`pageerror ${e.message}`));
  page.on("console", (m) => { if (m.type() === "error") errors.push(`console ${m.text()}`); });
  page.on("response", (r) => { if (r.url().includes("/v1/") && r.status() >= 100) failures.push(`${r.status()} ${r.request().method()} ${new URL(r.url()).pathname}`); });
  await page.setViewportSize({ width: 1440, height: 960 });
  await page.goto("/login");
  await page.locator("#organization").fill(creds!.org!);
  await page.locator("#login").fill(creds!.login!);
  await page.locator("#password").fill(creds!.password!);
  await page.getByRole("button", { name: /^sign in$/i }).click();
  await page.waitForTimeout(3000);
  console.log("AFTER", page.url(), JSON.stringify(failures), JSON.stringify(await page.getByRole("alert").allInnerTexts()));
  await expect(page.locator("main#main")).toBeVisible();
  for (const r of ROUTES) {
    await page.goto(r.path);
    await expect(page.getByRole("heading", { level: 1, name: r.heading }).first()).toBeVisible();
    await page.waitForTimeout(1500);
    if (["/", "/budgets", "/reconciliation", "/agent", "/health"].includes(r.path)) await capture(page, `${process.env.OUT}/live-${r.path === "/" ? "overview" : r.path.slice(1)}-1440-dark.png`, r.path !== "/agent");
  }
  console.log("FAILURES", JSON.stringify([...new Set(failures)]));
  console.log("ERRORS", JSON.stringify([...new Set(errors)].slice(0, 20)));
});
