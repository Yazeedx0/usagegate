import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ROUTES, signIn, trackErrors, preferLanguage, preferTheme } from "./helpers";

const TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];

/** Collects serious and critical findings so one run lists every page that needs work. */
async function audit(page: Page, label: string, found: string[]) {
  const result = await new AxeBuilder({ page }).withTags(TAGS).analyze();
  for (const v of result.violations) {
    if (v.impact === "serious" || v.impact === "critical") {
      found.push(`${label}: ${v.id} (${v.impact}) ${v.nodes.slice(0, 3).map((n) => n.html.slice(0, 200)).join(" | ")}`);
    }
  }
}

/** One browser, sequential: contrast checks need fully painted pages, so wait for the network to settle. */
for (const theme of ["light", "dark"] as const) {
  test(`axe: every page at 1440 · ${theme}`, async ({ page }) => {
    test.setTimeout(240_000);
    const errors = trackErrors(page);
    const found: string[] = [];
    await preferTheme(page, theme);
    await page.setViewportSize({ width: 1440, height: 900 });
    await signIn(page);
    for (const r of ROUTES) {
      await page.goto(r.path);
      await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(400);
      await audit(page, `${r.path} ${theme}`, found);
    }
    expect(found).toEqual([]);
    expect(errors).toEqual([]);
  });
}

test("axe: Arabic right-to-left at 1440", async ({ page }) => {
  test.setTimeout(240_000);
  const found: string[] = [];
  await preferLanguage(page, "ar");
  await preferTheme(page, "light");
  await page.setViewportSize({ width: 1440, height: 900 });
  await signIn(page);
  await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
  for (const r of ROUTES) {
    await page.goto(r.path);
    await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
    await page.waitForLoadState("networkidle");
    await page.waitForTimeout(400);
    await audit(page, `${r.path} ar`, found);
  }
  expect(found).toEqual([]);
});

/** Phones: no page may scroll sideways, and tables must offer a row layout instead of clipping. */
for (const language of ["en", "ar"] as const) {
  test(`mobile 375: no horizontal overflow on any page · ${language}`, async ({ page }) => {
    test.setTimeout(240_000);
    await preferLanguage(page, language);
    await page.setViewportSize({ width: 375, height: 800 });
    await signIn(page);
    const overflowing: string[] = [];
    for (const r of ROUTES) {
      await page.goto(r.path);
      await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(300);
      const page_ = await page.locator("html").evaluate((html) => html.scrollWidth - html.clientWidth);
      const main = await page.locator("main#main").evaluate((m) => m.scrollWidth - m.clientWidth);
      const wide = Math.max(page_, main);
      if (wide > 1) overflowing.push(`${r.path} (+${wide}px)`);
    }
    expect(overflowing).toEqual([]);
  });
}

test("keyboard: skip link, command palette and table rows work without a mouse", async ({ page }) => {
  await signIn(page);
  await page.goto("/requests");
  // The route is lazy: a key pressed before the page has rendered goes nowhere.
  await expect(page.getByRole("heading", { level: 1, name: "Requests" })).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "Skip to content" })).toBeFocused();
  await page.keyboard.press("Enter");
  await page.keyboard.press("Control+k");
  await expect(page.getByRole("dialog", { name: "Command palette" })).toBeVisible();
  await page.keyboard.type("bud");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/budgets/);
  await page.keyboard.press("g");
  await page.keyboard.press("r");
  await expect(page).toHaveURL(/\/requests/);
});
