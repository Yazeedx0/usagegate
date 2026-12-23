import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";
import { signIn, trackErrors, preferTheme } from "./helpers";

const DIRECTIONS = ["terminal", "precision", "finance", "intelligence"] as const;
const FRAME = "[data-testid=lab-frame]";

test("every direction shows the same facts, in light and dark, with no runtime errors", async ({ page }) => {
  const errors = trackErrors(page);
  for (const theme of ["light", "dark"] as const) {
    for (const d of DIRECTIONS) {
      await page.goto(`/design-lab?d=${d}&theme=${theme}`);
      const frame = page.locator(FRAME);
      await expect(frame.locator(`[data-direction=${d}]`)).toBeVisible();
      // Identical data: the same confirmed total and the same limit in every direction.
      await expect(frame).toContainText("$2,357.40");
      await expect(frame).toContainText("$3,000");
    }
  }
  expect(errors).toEqual([]);
});

test("the lab is isolated: no console shell, no sign-in, no network calls to the API", async ({ page }) => {
  const calls: string[] = [];
  page.on("request", (r) => { if (r.url().includes("/v1/")) calls.push(r.url()); });
  await page.goto("/design-lab");
  await expect(page.getByRole("heading", { level: 1, name: /four directions/i })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Main navigation" })).toHaveCount(0);
  expect(calls).toEqual([]);
  await expect(page.locator("html")).not.toHaveAttribute("data-design", /.+/);
});

test("axe: every direction, both themes, desktop and phone", async ({ page }) => {
  test.setTimeout(180_000);
  const found: string[] = [];
  for (const frame of ["desktop", "phone"] as const) {
    await page.setViewportSize(frame === "phone" ? { width: 390, height: 844 } : { width: 1440, height: 900 });
    for (const theme of ["light", "dark"] as const) {
      await preferTheme(page, theme);
      for (const d of DIRECTIONS) {
        await page.goto(`/design-lab?d=${d}&theme=${theme}&frame=${frame}`);
        await expect(page.locator(`[data-direction=${d}]`)).toBeVisible();
        const result = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"]).analyze();
        for (const v of result.violations) {
          if (v.impact === "serious" || v.impact === "critical") found.push(`${d} ${theme} ${frame}: ${v.id} ${v.nodes.slice(0, 2).map((n) => n.html.slice(0, 160)).join(" | ")}`);
        }
        const overflow = await page.locator("html").evaluate((h) => h.scrollWidth - h.clientWidth);
        if (overflow > 1) found.push(`${d} ${theme} ${frame}: horizontal overflow ${overflow}px`);
      }
    }
  }
  expect(found).toEqual([]);
});

test("each direction is interactive and keyboard reachable", async ({ page }) => {
  await page.goto("/design-lab?d=terminal");
  const cursor = page.getByRole("slider", { name: "Day cursor" });
  await cursor.focus();
  await expect(page.getByText(/Dec 21/).first()).toBeVisible();
  await page.keyboard.press("ArrowLeft");
  await expect(page.getByText("> Dec 20")).toBeVisible();
  await page.getByLabel("$").fill("budgets");
  await page.keyboard.press("Enter");
  await expect(page.getByText("Research Agent [strict]")).toBeVisible();

  await page.goto("/design-lab?d=precision");
  const day = page.getByRole("slider", { name: "Day" });
  await day.focus();
  const before = await page.locator("[aria-live=polite]").first().textContent();
  await page.keyboard.press("Home");
  await expect(page.locator("[aria-live=polite]").first()).not.toHaveText(before ?? "");

  await page.goto("/design-lab?d=finance");
  const row = page.getByRole("button", { name: /Less: confirmed spend/ });
  await row.click();
  await expect(page.getByText(/Cannot fall unless a signed adjustment/)).toBeVisible();

  await page.goto("/design-lab?d=intelligence");
  await page.getByRole("button", { name: "What is unpriced?" }).click();
  await expect(page.getByText(/no price on file/).first()).toBeVisible();
});

test("the preview is off by default, turns on from Settings, applies to the console and turns off again", async ({ page }) => {
  const errors = trackErrors(page);
  await signIn(page);
  await expect(page.locator("html")).not.toHaveAttribute("data-design", /.+/);
  await expect(page.getByTestId("position-statement")).toHaveCount(0);

  // Turn it on from the Settings page, the way a user would find it.
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Settings" }).click();
  await page.getByRole("radio", { name: "On" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-design", "finance");
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Overview" }).click();
  const statement = page.getByTestId("position-statement");
  await expect(statement).toBeVisible();
  // Four separate commitments and an available line, never one blended number.
  for (const label of ["Less: confirmed", "Less: provisional", "Less: uncertain", "Less: active holds", "Available"]) await expect(statement).toContainText(label);

  // The preference survives a reload, and the topbar always offers the way back.
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-design", "finance");
  await page.getByRole("button", { name: /Design preview · Turn off/ }).click();
  await expect(page.locator("html")).not.toHaveAttribute("data-design", /.+/);
  await expect(page.getByTestId("position-statement")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("axe: the console pages stay accessible with the preview on, light and dark", async ({ page }) => {
  test.setTimeout(240_000);
  const found: string[] = [];
  for (const theme of ["light", "dark"] as const) {
    await page.addInitScript(() => {
      const raw = localStorage.getItem("ug.ui");
      const state = raw ? (JSON.parse(raw) as { state: Record<string, unknown>; version: number }) : { state: {}, version: 1 };
      state.state.designPreview = true;
      localStorage.setItem("ug.ui", JSON.stringify(state));
    });
    await preferTheme(page, theme);
    await page.setViewportSize({ width: 1440, height: 900 });
    await signIn(page);
    for (const path of ["/", "/budgets", "/requests", "/ledger", "/leases", "/settings"]) {
      await page.goto(path);
      await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(300);
      const result = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"]).analyze();
      for (const v of result.violations) {
        if (v.impact === "serious" || v.impact === "critical") found.push(`${path} ${theme}: ${v.id} ${v.nodes.slice(0, 2).map((n) => n.html.slice(0, 160)).join(" | ")}`);
      }
    }
  }
  expect(found).toEqual([]);
});
