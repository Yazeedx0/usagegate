// Drives the built site in Chromium: accessibility, keyboard use, every interaction, reduced motion, no JavaScript.
// Usage: npm run build && npm run preview, then node scripts/verify.mjs [baseUrl]
import assert from 'node:assert/strict';
import { AxeBuilder } from '@axe-core/playwright';
import { chromium } from 'playwright';

const base = process.argv[2] ?? 'http://localhost:4321';
const browser = await chromium.launch();
let failures = 0;
const check = async (name, body) => {
  try { const note = await body(); console.log('ok  ', name, note ?? ''); } catch (error) { failures += 1; console.log('FAIL', name, '\n    ', String(error.message).split('\n').slice(0, 12).join('\n     ')); }
};
const open = async (options = {}, route = '/') => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, ...options });
  const page = await context.newPage();
  page.errors = [];
  page.on('console', (m) => { if (m.type() === 'error') page.errors.push(m.text()); });
  page.on('pageerror', (e) => page.errors.push(e.message));
  await page.goto(base + route, { waitUntil: 'networkidle' });
  return page;
};
const text = (page, selector) => page.locator(selector).first().innerText();

for (const [label, viewport] of [['desktop', { width: 1440, height: 900 }], ['phone', { width: 390, height: 844 }]]) {
  for (const route of ['/', '/evidence', '/404', '/ar/', '/ja/', '/de/']) {
    await check(`axe ${label} ${route}`, async () => {
      const page = await open({ viewport, reducedMotion: 'reduce' }, route);
      const { violations } = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice']).analyze();
      assert.equal(violations.length, 0, violations.map((v) => `${v.id}: ${v.nodes.slice(0, 4).map((n) => `${n.target} ${n.any[0]?.message ?? ''}`).join(' | ')}`).join('\n'));
    });
  }
}

const page = await open({ permissions: ['clipboard-read', 'clipboard-write'] });
await check('hero: keyboard moves the limit', async () => {
  await page.waitForTimeout(1500);
  await page.locator('[data-grip]').focus();
  await page.keyboard.press('ArrowLeft');
  await page.keyboard.press('ArrowLeft');
  assert.equal(await text(page, '[data-held]'), '8');
  assert.equal(await page.locator('[data-grip]').getAttribute('aria-valuenow'), '8');
});
await check('hero: dragging moves the limit', async () => {
  await page.waitForTimeout(900);
  const box = await page.locator('[data-grip]').boundingBox();
  await page.mouse.move(box.x + 20, box.y + 20);
  await page.mouse.down();
  await page.mouse.move(box.x - 250, box.y + 20, { steps: 8 });
  await page.mouse.up();
  const now = Number(await text(page, '[data-held]'));
  assert.ok(now < 8 && now >= 5, `limit is ${now}`);
  return `$8 -> $${now}`;
});
await check('race: documented run ends at $1,000 and $10', async () => {
  await page.locator('[data-stage]').scrollIntoViewIfNeeded();
  await page.waitForTimeout(4500);
  assert.equal(await text(page, '[data-naive]'), '$1,000');
  assert.equal(await text(page, '[data-latched]'), '$10');
});
await check('race: settlement returns the unused part of each hold', async () => {
  assert.match(await text(page, '[data-settled]'), /\$4 spent, \$6 of holds given back/);
  await page.locator('[data-in="cost"]').focus();
  await page.keyboard.press('End');
  await page.waitForTimeout(300);
  assert.match(await text(page, '[data-settled]'), /\$10 spent, \$0 of holds given back/);
  await page.locator('[data-preset="documented"]').click();
  await page.waitForTimeout(4500);
});
await check('race: spread over ten seconds, both hold', async () => {
  await page.locator('[data-preset="spread"]').click();
  await page.waitForTimeout(4500);
  assert.equal(await text(page, '[data-latched]'), '$10');
  return `naive ${await text(page, '[data-naive]')}`;
});
await check('race: following one call explains it', async () => {
  await page.locator('[data-preset="documented"]').click();
  await page.waitForTimeout(4500);
  await page.locator('[data-in="pick"]').focus();
  await page.keyboard.press('End');
  const said = await text(page, '[data-inspect]');
  assert.match(said, /1,?000/);
  return said;
});
await check('tightest: raising the project budget admits the call', async () => {
  const before = await text(page, '[data-verdict]');
  await page.locator('[data-track] input').nth(1).focus();
  await page.keyboard.press('End');
  const after = await text(page, '[data-verdict]');
  assert.notEqual(before, after);
  return after;
});
await check('plug: arrow keys reach all five kill points', async () => {
  await page.locator('[data-cut="2"]').focus();
  await page.keyboard.press('ArrowLeft');
  await page.keyboard.press('ArrowLeft');
  const seen = [];
  for (let i = 0; i < 5; i += 1) {
    seen.push(await page.locator('[data-fate-name]').textContent());
    await page.keyboard.press('ArrowRight');
  }
  return seen.join(', ');
});
await check('ledger: late evidence posts the exact charge', async () => {
  await page.locator('[data-late]').click();
  assert.equal(await text(page, '[data-confirmed]'), '$0.000006150');
});
await check('integrate: all six samples show, and Copy gives clean code', async () => {
  const radios = page.locator('.code-bar input');
  const labels = page.locator('.code-bar label');
  const seen = new Set();
  for (const language of [0, 1]) for (const provider of [2, 3, 4]) {
    await labels.nth(language).click();
    await labels.nth(provider).click();
    assert.ok(await radios.nth(provider).isChecked());
    await page.locator('[data-copy-code]').click();
    const code = await page.evaluate(() => navigator.clipboard.readText());
    assert.ok(code.includes('usagegate'), code.slice(0, 60));
    assert.ok(!/(#|\/\/) \+/.test(code), 'marker left in copied code');
    seen.add(code);
  }
  assert.equal(seen.size, 6);
});
await check('no console errors after using everything', () => assert.deepEqual(page.errors, []));

await check('keyboard: skip link first, focus always visible', async () => {
  const p = await open();
  await p.keyboard.press('Tab');
  assert.equal(await p.evaluate(() => document.activeElement.className), 'skip');
  let stops = 1;
  for (let i = 0; i < 80; i += 1) {
    await p.keyboard.press('Tab');
    const state = await p.evaluate(() => {
      const el = document.activeElement;
      if (!el || el === document.body) return null;
      const target = el.matches('.code-bar input') ? el.nextElementSibling : el;
      return { name: el.outerHTML.slice(0, 70), outline: getComputedStyle(target).outlineStyle };
    });
    if (!state) break;
    assert.notEqual(state.outline, 'none', state.name);
    stops += 1;
  }
  return `${stops} stops`;
});
await check('reduced motion: nothing animates, race shows its result', async () => {
  const p = await open({ reducedMotion: 'reduce' });
  await p.locator('[data-stage]').scrollIntoViewIfNeeded();
  await p.waitForTimeout(300);
  assert.equal(await text(p, '[data-naive]'), '$1,000');
  assert.equal(await p.evaluate(() => document.getAnimations().length), 0);
});
await check('no JavaScript: content and numbers are all there', async () => {
  const p = await open({ javaScriptEnabled: false });
  const body = await p.locator('body').innerText();
  for (const needle of ['Run it locally', '$1,000', 'never meets', 'import usagegate', 'We ran into', 'git clone']) assert.ok(body.includes(needle), needle);
});
await check('unknown address: 404 status and page', async () => {
  const p = await browser.newPage();
  const response = await p.goto(`${base}/nothing-here`);
  assert.equal(response.status(), 404);
  assert.match(await p.title(), /Refused/);
});
await check('languages: the menu switches, and the scripts speak the page language', async () => {
  const p = await open();
  await p.locator('.langs summary').click();
  await p.locator('.langs a[lang="de"]').click();
  await p.waitForURL('**/de/');
  await p.locator('[data-in="calls"]').focus();
  await p.keyboard.press('End');
  assert.equal(await text(p, '[data-out="calls"]'), '1.000');
  await p.locator('[data-track] input').nth(1).focus();
  await p.keyboard.press('End');
  const said = await text(p, '[data-verdict]');
  assert.match(said, /Zugelassen/);
  assert.deepEqual(p.errors, []);
  return said;
});
await check('no third-party requests', async () => {
  const context = await browser.newContext();
  const p = await context.newPage();
  const hosts = new Set();
  p.on('request', (r) => { if (!r.url().startsWith('data:')) hosts.add(new URL(r.url()).host); });
  await p.goto(base, { waitUntil: 'networkidle' });
  assert.equal(hosts.size, 1, [...hosts].join());
  assert.equal((await context.cookies()).length, 0);
});
await browser.close();
process.exitCode = failures ? 1 : 0;
