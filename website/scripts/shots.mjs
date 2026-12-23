// Screenshots for review. Usage: node scripts/shots.mjs [outDir] [baseUrl]
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright';

const out = path.resolve(process.argv[2] ?? 'docs/screenshots');
const base = process.argv[3] ?? 'http://localhost:4321';
const only = process.argv[4];
const sizes = [[1920, 1080], [1440, 900], [1280, 800], [768, 1024], [390, 844], [375, 812]];
fs.mkdirSync(out, { recursive: true });
const browser = await chromium.launch();
let failed = false;
for (const [width, height] of sizes) {
  if (only && !only.split(',').includes(String(width))) continue;
  const page = await browser.newPage({ viewport: { width, height }, isMobile: width < 500, hasTouch: width < 500, deviceScaleFactor: width < 500 ? 2 : 1 });
  page.on('console', (m) => { if (['error', 'warning'].includes(m.type()) && !m.location().url.endsWith('/nothing-here')) { failed = true; console.log(width, m.type(), m.text()); } });
  page.on('pageerror', (e) => { failed = true; console.log(width, 'pageerror', e.message); });
  await page.goto(base, { waitUntil: 'networkidle' });
  await page.waitForTimeout(1600);
  const shot = (name) => page.screenshot({ path: `${out}/${name}-${width}.jpg`, quality: 60, type: 'jpeg' });
  await shot('hero');
  for (const id of ['race', 'direct', 'integrate', 'hierarchy', 'crash', 'ledger', 'console', 'measured', 'run']) {
    await page.evaluate((i) => document.getElementById(i).scrollIntoView({ behavior: 'instant' }), id);
    await page.waitForTimeout(id === 'race' ? 600 : 500);
    if (id === 'race') { await page.locator('[data-stage]').scrollIntoViewIfNeeded(); await page.waitForTimeout(4200); await page.evaluate(() => document.getElementById('race').scrollIntoView({ behavior: 'instant' })); }
    // Bars that grow when seen need to be seen first.
    if (id === 'measured') { await page.locator('[data-over]').scrollIntoViewIfNeeded(); await page.waitForTimeout(1500); }
    const section = await page.locator(`#${id}`).boundingBox();
    await page.locator(`#${id}`).screenshot({ path: `${out}/${id}-${width}.jpg`, quality: 60, type: 'jpeg' });
    if (section.width > width + 0.5) { failed = true; console.log(width, id, 'wider than viewport', section.width); }
  }
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  if (overflow > 0) { failed = true; console.log(width, 'horizontal overflow', overflow); }
  await page.evaluate(() => scrollTo({ top: 1e6, behavior: 'instant' }));
  await page.waitForTimeout(300);
  await shot('foot');
  for (const [name, route] of [['evidence', '/evidence'], ['404', '/nothing-here']]) {
    // The dev and preview servers answer 404 here, which the browser logs; that one is expected.
    await page.goto(base + route, { waitUntil: 'networkidle' });
    await page.waitForTimeout(400);
    const extra = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    if (extra > 0) { failed = true; console.log(width, name, 'horizontal overflow', extra); }
    await page.screenshot({ path: `${out}/${name}-${width}.jpg`, quality: 60, type: 'jpeg', fullPage: name === 'evidence' });
  }
  await page.close();
}
await browser.close();
process.exitCode = failed ? 1 : 0;
