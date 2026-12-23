import { test } from "@playwright/test";
import { ROUTES, capture, signIn, preferTheme } from "./helpers";

/** Visual QA captures of the demo build. Output: docs/frontend/screenshots/. */
const OUT = "../docs/frontend/screenshots";
const slug = (p: string) => (p === "/" ? "overview" : p.slice(1).replace(/\//g, "-"));

for (const theme of ["dark", "light"] as const) {
  test(`all pages · 1440 · ${theme}`, async ({ page }) => {
    test.setTimeout(180_000);
    await preferTheme(page, theme);
    await page.setViewportSize({ width: 1440, height: 960 });
    await signIn(page);
    for (const r of ROUTES) {
      await page.goto(r.path);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(700);
      await capture(page, `${OUT}/${slug(r.path)}-1440-${theme}.png`, r.path !== "/agent");
    }
    await page.goto("/login");
  });
}

const RESPONSIVE = ["/", "/requests", "/budgets", "/agent"];
for (const width of [375, 768, 1280, 1920]) {
  test(`responsive · ${width}`, async ({ page }) => {
    test.setTimeout(120_000);
    await preferTheme(page, width === 768 ? "light" : "dark");
    await page.setViewportSize({ width, height: width < 800 ? 900 : 1000 });
    await signIn(page);
    for (const path of RESPONSIVE) {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(700);
      await capture(page, `${OUT}/${slug(path)}-${width}.png`, width !== 1920 && path !== "/agent");
    }
  });
}

test("flows · agent answer, approval card, request detail, login", async ({ page }) => {
  test.setTimeout(120_000);
  await preferTheme(page, "dark");
  await page.setViewportSize({ width: 1440, height: 960 });
  await page.goto("/login");
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${OUT}/login-1440-dark.png` });
  await signIn(page);
  const nav = page.getByRole("navigation", { name: "Main navigation" });
  await nav.getByRole("link", { name: "AI Agent" }).click();
  await page.getByRole("button", { name: "Why did our AI spending increase yesterday?" }).click();
  const answer = page.getByRole("article").last();
  await answer.getByText(/every figure comes from a server tool result/i).waitFor({ timeout: 20_000 });
  await page.waitForTimeout(800);
  await page.screenshot({ path: `${OUT}/agent-answer-1440-dark.png` });
  await answer.getByRole("button", { name: /prepare a proposal/i }).click();
  await answer.getByLabel("Budget").selectOption({ label: "AI Tutor" });
  await answer.getByLabel(/reason/i).fill("Grading launch for acme-edu");
  await answer.getByRole("button", { name: "Preview change" }).click();
  await page.getByRole("group", { name: "Proposed budget change" }).scrollIntoViewIfNeeded();
  await page.waitForTimeout(500);
  await page.screenshot({ path: `${OUT}/agent-approval-1440-dark.png` });
  await nav.getByRole("link", { name: "AI Agent" }).click();
  await page.getByRole("button", { name: "New", exact: true }).click();
  await page.getByRole("button", { name: "ليش ارتفعت الفاتورة مبارح؟" }).click();
  await page.getByRole("article").last().getByText(/كل الأرقام من أدوات الخادم/).waitFor({ timeout: 20_000 });
  await page.waitForTimeout(600);
  await page.screenshot({ path: `${OUT}/agent-arabic-1440-dark.png` });
  await nav.getByRole("link", { name: "Requests" }).click();
  const table = page.getByRole("table", { name: "Requests" });
  await table.getByText("claude-sonnet-4.5").first().waitFor();
  await table.getByRole("row").nth(1).click();
  await page.waitForTimeout(900);
  await page.screenshot({ path: `${OUT}/request-detail-1440-dark.png` });
  await page.keyboard.press("Escape");
  await nav.getByRole("link", { name: "Customers" }).click();
  await page.getByRole("link", { name: /manage customers/i }).click();
  await page.getByRole("heading", { name: "Plan templates" }).waitFor();
  await page.waitForTimeout(800);
  await capture(page, `${OUT}/customers-registry-1440-dark.png`);
  await page.goto("/alerts");
  await page.getByText("Delivery diagnostics").waitFor();
  await page.getByText("discrepancy").first().click();
  await page.waitForTimeout(700);
  await capture(page, `${OUT}/alerts-diagnostics-1440-dark.png`);
});

/** Design Lab: every direction, both themes, desktop and a 390 px phone. Output: docs/frontend/screenshots/design-lab/. */
const LAB = `${OUT}/design-lab`;
const DIRECTIONS = ["terminal", "precision", "finance", "intelligence"] as const;
for (const [name, size] of [["desktop", { width: 1440, height: 960 }], ["mobile", { width: 390, height: 844 }]] as const) {
  test(`design lab · ${name}`, async ({ page }) => {
    test.setTimeout(180_000);
    for (const theme of ["light", "dark"] as const) {
      await preferTheme(page, theme);
      await page.setViewportSize(size);
      for (const d of DIRECTIONS) {
        await page.goto(`/design-lab?d=${d}&theme=${theme}`);
        await page.locator(`[data-direction=${d}]`).waitFor();
        await page.waitForTimeout(300);
        await capture(page, `${LAB}/${d}-${name}-${theme}.png`, true);
      }
    }
  });
}

test("design lab · finance preview across the console", async ({ page }) => {
  test.setTimeout(180_000);
  for (const theme of ["light", "dark"] as const) {
    await page.addInitScript(() => {
      const raw = localStorage.getItem("ug.ui");
      const state = raw ? (JSON.parse(raw) as { state: Record<string, unknown>; version: number }) : { state: {}, version: 1 };
      state.state.designPreview = true;
      localStorage.setItem("ug.ui", JSON.stringify(state));
    });
    await preferTheme(page, theme);
    await page.setViewportSize({ width: 1440, height: 960 });
    await signIn(page);
    for (const path of ["/", "/budgets", "/requests", "/leases"]) {
      await page.goto(path);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(700);
      await capture(page, `${LAB}/preview-${slug(path)}-${theme}.png`, true);
    }
  }
});
