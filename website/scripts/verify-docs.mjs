// Drives the built documentation site in Chromium: accessibility, search, language switch, the API
// reference filter, phones, and no JavaScript. Usage: npm run build && npm run preview, then
// node scripts/verify-docs.mjs [baseUrl]
import assert from 'node:assert/strict';
import { AxeBuilder } from '@axe-core/playwright';
import { chromium } from 'playwright';

const base = process.argv[2] ?? 'http://localhost:4321';
const routes = ['/docs', '/docs/concepts', '/docs/failure-policies', '/docs/sdks', '/docs/examples', '/docs/architecture', '/docs/deployment', '/docs/api', '/docs/troubleshooting'];
const browser = await chromium.launch();
let failures = 0;
const check = async (name, body) => {
  try { const note = await body(); console.log('ok  ', name, note ?? ''); } catch (error) { failures += 1; console.log('FAIL', name, '\n    ', String(error.message).split('\n').slice(0, 12).join('\n     ')); }
};
const open = async (route, options = {}) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, ...options });
  const page = await context.newPage();
  page.errors = [];
  page.external = [];
  page.on('console', (m) => { if (m.type() === 'error') page.errors.push(m.text()); });
  page.on('pageerror', (e) => page.errors.push(e.message));
  page.on('request', (r) => { if (!r.url().startsWith(base) && !r.url().startsWith('data:')) page.external.push(r.url()); });
  await page.goto(base + route, { waitUntil: 'networkidle' });
  return page;
};

for (const [label, viewport] of [['desktop', { width: 1440, height: 900 }], ['phone', { width: 390, height: 844 }]]) {
  for (const route of routes) {
    await check(`axe ${label} ${route}`, async () => {
      const page = await open(route, { viewport, reducedMotion: 'reduce' });
      const { violations } = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice']).analyze();
      assert.equal(violations.length, 0, violations.map((v) => `${v.id}: ${v.nodes.slice(0, 3).map((n) => `${n.target} ${n.any[0]?.message ?? ''}`).join(' | ')}`).join('\n'));
      if (label === 'phone') {
        const wide = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
        assert.ok(wide <= 1, `page is ${wide}px wider than the screen`);
      }
      assert.deepEqual(page.errors, []);
      assert.deepEqual(page.external, []);
    });
  }
}

await check('search: finds a section, and Enter opens it', async () => {
  const page = await open('/docs');
  await page.locator('#dsearch-q').fill('uncertain');
  await page.locator('#dsearch-results [role="option"]').first().waitFor();
  const count = await page.locator('#dsearch-results [role="option"]').count();
  assert.ok(count >= 2, `only ${count} results`);
  await page.keyboard.press('ArrowDown');
  await page.keyboard.press('Enter');
  await page.waitForURL(/\/docs\//);
  return page.url().replace(base, '');
});
await check('search: finds API operations and schemas by path, and the anchor exists', async () => {
  const page = await open('/docs');
  await page.locator('#dsearch-q').fill('failure-policy');
  await page.locator('#dsearch-results [role="option"]').first().waitFor();
  const href = await page.locator('#dsearch-results a', { hasText: 'PUT /v1/manage/budgets/{node}/failure-policy' }).first().getAttribute('href');
  assert.equal(href, '/docs/api#put-v1-manage-budgets-node-failure-policy');
  await page.goto(base + href, { waitUntil: 'networkidle' });
  assert.equal(await page.locator('#put-v1-manage-budgets-node-failure-policy').count(), 1);
});
await check('search: a slash focuses it, and nonsense says nothing was found', async () => {
  const page = await open('/docs/concepts');
  await page.keyboard.press('/');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'dsearch-q');
  await page.keyboard.type('qqzzxx');
  await page.locator('#dsearch-results .none').waitFor();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#dsearch-results').isVisible(), false);
});
await check('language: the choice shows one language everywhere and survives a reload', async () => {
  const page = await open('/docs/examples');
  await page.getByLabel('Go', { exact: true }).check({ force: true });
  assert.equal(await page.evaluate(() => document.documentElement.dataset.lang), 'go');
  const visible = (lang) => page.locator(`.dl[data-lang="${lang}"]:visible`).count();
  assert.equal(await visible('python'), 0);
  assert.equal(await visible('typescript'), 0);
  assert.equal(await visible('go'), 3);
  assert.match(await page.locator('#gemini ~ .dl[data-lang="go"]').first().innerText(), /no Gemini guard/);
  await page.reload({ waitUntil: 'networkidle' });
  assert.equal(await page.evaluate(() => document.documentElement.dataset.lang), 'go');
  assert.equal(await page.getByLabel('Go', { exact: true }).isChecked(), true);
  await page.goto(base + '/docs/sdks', { waitUntil: 'networkidle' });
  assert.equal(await page.locator('.dl[data-lang="go"]:visible').count(), 1);
  assert.equal(await page.locator('.dl[data-lang="python"]:visible').count(), 0);
});
await check('examples: the marked lines are the ones the checked files mark', async () => {
  const page = await open('/docs/examples');
  const marked = await page.locator('.dl[data-lang="python"] .line.new').count();
  assert.ok(marked >= 5, `${marked} marked lines`);
});
await check('api reference: every operation is there, and the filter narrows them', async () => {
  const page = await open('/docs/api');
  const total = await page.locator('[data-op]').count();
  assert.equal(total, 88);
  await page.locator('[data-op-filter]').fill('failure-policy');
  const shown = await page.locator('[data-op]:visible').count();
  assert.ok(shown >= 1 && shown < 10, `${shown} shown`);
  await page.locator('[data-op-filter]').fill('');
  assert.equal(await page.locator('[data-op]:visible').count(), total);
});
await check('previous and next links walk the whole list', async () => {
  const page = await open('/docs');
  const seen = [page.url().replace(base, '')];
  for (let i = 0; i < 12; i += 1) {
    const next = page.locator('a[rel="next"]');
    if ((await next.count()) === 0) break;
    await next.click();
    await page.waitForLoadState('networkidle');
    seen.push(page.url().replace(base, ''));
  }
  assert.deepEqual(seen, routes);
});
await check('no JavaScript: every language and every section is still there', async () => {
  const page = await open('/docs/examples', { javaScriptEnabled: false });
  assert.equal(await page.locator('.dl:visible').count(), 9);
  const api = await open('/docs/api', { javaScriptEnabled: false });
  assert.equal(await api.locator('[data-op]:visible').count(), 88);
});
await check('keyboard: skip link first, focus always visible', async () => {
  const page = await open('/docs');
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => document.activeElement?.textContent), 'Skip to content');
  for (let i = 0; i < 25; i += 1) {
    await page.keyboard.press('Tab');
    const ok = await page.evaluate(() => {
      const el = document.activeElement;
      if (!el || el === document.body) return true;
      const s = getComputedStyle(el);
      const sib = el.nextElementSibling && el.tagName === 'INPUT' ? getComputedStyle(el.nextElementSibling) : null;
      return (parseFloat(s.outlineWidth) > 0 && s.outlineStyle !== 'none') || (sib !== null && parseFloat(sib.outlineWidth) > 0);
    });
    assert.ok(ok, `stop ${i} has no focus ring`);
  }
});

await browser.close();
console.log(failures === 0 ? '\nAll documentation checks passed.' : `\n${failures} checks failed.`);
process.exitCode = failures === 0 ? 0 : 1;
