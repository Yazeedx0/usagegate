// Measures Anybody's advance widths at both ends of its width axis (weight 900, em units).
// Advances are linear in the axis, so two samples per glyph are enough to typeset any width.
import fs from 'node:fs';
import { chromium } from 'playwright';

const font = fs.readFileSync(new URL('../public/fonts/anybody.woff2', import.meta.url)).toString('base64');
const browser = await chromium.launch();
const page = await browser.newPage();
await page.setContent(`<style>@font-face{font-family:A;src:url(data:font/woff2;base64,${font});font-weight:100 900;font-stretch:50% 150%}</style><p style="font:900 1000px A;white-space:pre">x</p>`);
await page.evaluate(() => document.fonts.ready);
const table = await page.evaluate(() => {
  const host = document.querySelector('p');
  const out = {};
  for (const char of ' ABCDEFGHIJKLMNOPQRSTUVWXYZ.') {
    out[char] = ['50%', '150%'].map((stretch) => {
      const span = document.createElement('span');
      span.style.fontStretch = stretch;
      span.textContent = char;
      host.replaceChildren(span);
      return Math.round(span.getBoundingClientRect().width) / 1000;
    });
  }
  return out;
});
await browser.close();
fs.writeFileSync(new URL('../src/scripts/glyphs.json', import.meta.url), `${JSON.stringify(table)}\n`);
console.log(table);
