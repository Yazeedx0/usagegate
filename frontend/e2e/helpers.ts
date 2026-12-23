import { expect, type Page } from "@playwright/test";

export async function preferTheme(page: Page, theme: "light" | "dark") {
  await page.addInitScript((t) => {
    const raw = localStorage.getItem("ug.ui");
    const state = raw ? (JSON.parse(raw) as { state: Record<string, unknown>; version: number }) : { state: {}, version: 1 };
    state.state.theme = t;
    localStorage.setItem("ug.ui", JSON.stringify(state));
  }, theme);
}

/** Signs in with the demo build's prefilled credentials. */
export async function signIn(page: Page) {
  await page.goto("/login");
  const button = page.getByRole("button", { name: /^sign in$/i });
  // The main region exists at every viewport; the sidebar navigation is a drawer on mobile.
  const shell = page.locator("main#main");
  await expect(button.or(shell).first()).toBeVisible();
  if (await button.isVisible()) await button.click({ timeout: 5000 }).catch(() => undefined);
  await expect(shell).toBeVisible();
}

/** Collects uncaught errors and console errors so every test can assert a clean run. */
export function trackErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
  page.on("console", (m) => {
    if (m.type() === "error") errors.push(`console: ${m.text()}`);
  });
  return errors;
}

export const ROUTES: { path: string; heading: RegExp }[] = [
  { path: "/", heading: /^overview$/i },
  { path: "/analytics", heading: /^analytics$/i },
  { path: "/requests", heading: /^requests$/i },
  { path: "/agent", heading: /investigat/i },
  { path: "/budgets", heading: /^budgets$/i },
  { path: "/customers", heading: /^customers$/i },
  { path: "/projects", heading: /^projects$/i },
  { path: "/leases", heading: /^client leases$/i },
  { path: "/ledger", heading: /financial ledger/i },
  { path: "/reconciliation", heading: /^reconciliation$/i },
  { path: "/uncertain", heading: /uncertain charges/i },
  { path: "/providers", heading: /providers & models/i },
  { path: "/pricing", heading: /^pricing$/i },
  { path: "/health", heading: /system health/i },
  { path: "/alerts", heading: /^alerts$/i },
  { path: "/keys", heading: /api keys/i },
  { path: "/team", heading: /team & access/i },
  { path: "/audit", heading: /audit log/i },
  { path: "/settings", heading: /^settings$/i },
];

/** The shell scrolls inside <main>; grow the viewport to its content to capture the whole page. */
export async function capture(page: Page, path: string, full = true) {
  const size = page.viewportSize() ?? { width: 1440, height: 960 };
  if (full) {
    const height = await page.locator("main#main").evaluate((el) => el.scrollHeight + 48);
    await page.setViewportSize({ width: size.width, height: Math.min(Math.max(height, size.height), 5000) });
    await page.waitForTimeout(500);
  }
  await page.screenshot({ path });
  await page.setViewportSize(size);
}

export async function preferLanguage(page: Page, language: "en" | "ar") {
  await page.addInitScript((l) => {
    const raw = localStorage.getItem("ug.ui");
    const state = raw ? (JSON.parse(raw) as { state: Record<string, unknown>; version: number }) : { state: {}, version: 1 };
    state.state.language = l;
    localStorage.setItem("ug.ui", JSON.stringify(state));
  }, language);
}
