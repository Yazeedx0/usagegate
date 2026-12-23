import { expect, test } from "@playwright/test";
import { signIn, trackErrors } from "./helpers";

/**
 * The demo story end to end: spike on the overview, investigate with the agent, prepare a
 * proposal, approve it through the approval endpoints, and see the budget and audit log change.
 */
test("spike → agent investigation → approved budget change → audit record", async ({ page }) => {
  // The demo world is built around the current date, and its strict monthly budgets thin out spend late in a
  // month, when the fixed +47% spike no longer counts as unusual. A fixed mid-month clock keeps the story stable.
  await page.clock.setFixedTime(new Date("2026-12-16T12:00:00Z"));
  const errors = trackErrors(page);
  await signIn(page);

  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
  await expect(page.getByText(/unusual spend on/i)).toBeVisible();

  // Navigate inside the app: the demo adapter keeps its state in memory, like a live session.
  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "AI Agent" }).click();
  await page.getByRole("button", { name: "Why did our AI spending increase yesterday?" }).click();
  const answer = page.getByRole("article").last();
  await expect(answer.getByText(/up 47\.0%/)).toBeVisible({ timeout: 20_000 });
  await expect(answer.getByText(/every figure comes from a server tool result/i)).toBeVisible();

  await answer.getByRole("button", { name: /prepare a proposal/i }).click();
  await answer.getByLabel("Budget").selectOption({ label: "AI Tutor" });
  await answer.getByLabel("Percent").fill("20");
  await answer.getByLabel(/reason/i).fill("Grading launch for acme-edu");
  await answer.getByRole("button", { name: "Preview change" }).click();

  const card = page.getByRole("group", { name: "Proposed budget change" });
  await expect(card.getByText("$1,400.00")).toBeVisible();
  await expect(card.getByText("$1,680.00")).toBeVisible();
  await card.getByRole("button", { name: "Approve change" }).click();
  await expect(card.getByText(/applied by the server/i)).toBeVisible();

  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Budgets" }).click();
  await page.getByRole("row", { name: /AI Tutor/ }).first().click();
  await expect(page.getByText(/Limit \$1,400\.00 → \$1,680\.00/)).toBeVisible();

  await page.getByRole("navigation", { name: "Main navigation" }).getByRole("link", { name: "Audit Log" }).click();
  await page.getByLabel("Resource").selectOption("approval");
  await expect(page.getByRole("cell", { name: "approval" }).first()).toBeVisible();
  expect(errors).toEqual([]);
});
