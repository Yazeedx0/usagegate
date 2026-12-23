// Lays out every language at desktop and phone width and reports text that is cut off, off the page, or
// running over the latch. Usage: node scripts/langs.mjs [outDir] [baseUrl] [codes]
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright';

const out = path.resolve(process.argv[2] ?? 'docs/screenshots/languages');
const base = process.argv[3] ?? 'http://localhost:4321';
const codes = process.argv[4]?.split(',') ?? fs.readdirSync(new URL('../src/i18n/', import.meta.url)).filter((f) => f.endsWith('.json')).map((f) => f.slice(0, -5));
fs.mkdirSync(out, { recursive: true });
const browser = await chromium.launch();
let problems = 0;
for (const code of codes) for (const [width, height] of [[1440, 900], [390, 844]]) {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', isMobile: width < 500, hasTouch: width < 500 });
  const complain = (...what) => { problems += 1; console.log(code, width, ...what); };
  page.on('console', (m) => { if (m.type() === 'error') complain('console', m.text()); });
  page.on('pageerror', (e) => complain('pageerror', e.message));
  await page.goto(`${base}/${code === 'en' ? '' : `${code}/`}`, { waitUntil: 'networkidle' });
  await page.waitForTimeout(300);
  const found = await page.evaluate(() => {
    const wide = document.documentElement.clientWidth;
    const issues = [];
    if (document.documentElement.scrollWidth > wide) issues.push(`page is ${document.documentElement.scrollWidth - wide}px too wide`);
    const bars = [...document.querySelectorAll('.latch')].map((b) => b.getBoundingClientRect());
    const walker = document.createTreeWalker(document.querySelector('body'), NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    while (walker.nextNode()) {
      const node = walker.currentNode;
      const el = node.parentElement;
      if (!node.data.trim() || el.closest('script, style, pre, .cmd, .sr, .press, .skip, .langs ul, .eleven, .grip')) continue;
      const style = getComputedStyle(el);
      if (style.visibility === 'hidden' || style.color === 'rgba(0, 0, 0, 0)') continue;
      range.selectNodeContents(node);
      for (const box of range.getClientRects()) {
        if (box.width < 2) continue;
        const name = `"${node.data.trim().slice(0, 30)}"`;
        if (box.left < -1 || box.right > wide + 1) issues.push(`off the page: ${name}`);
        // The race panel sits on top of the bar, so its text cannot collide with it.
        else if (!el.closest('.race-panel') && bars.some((b) => box.bottom > b.top + 2 && box.top < b.bottom - 2 && box.right > b.left + 2 && box.left < b.right - 2)) issues.push(`on the latch: ${name}`);
        else continue;
        break;
      }
    }
    const [, ...lines] = [null, ...document.querySelectorAll('.hero-words .press')];
    const latch = document.querySelector('.hero .latch').getBoundingClientRect().left;
    for (const line of lines) {
      const right = Math.max(...[...line.children].map((c) => c.getBoundingClientRect().right));
      if (Math.abs(right - latch) > 24) issues.push(`headline line "${line.textContent}" ends ${Math.round(right - latch)}px from the latch`);
    }
    return issues;
  });
  found.forEach((f) => complain(f));
  await page.screenshot({ path: `${out}/${code}-${width}.jpg`, type: 'jpeg', quality: 60 });
  if (process.argv[5]) await page.screenshot({ path: `${out}/${code}-${width}-full.jpg`, type: 'jpeg', quality: 55, fullPage: true });
  await page.close();
}
await browser.close();
console.log(problems ? `${problems} problems` : `${codes.length} languages, no problems`);
process.exitCode = problems ? 1 : 0;
