// Renders the social card, icons and the proposed mark from the site's own type and colours.
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright';
import { fitLine } from '../src/scripts/fit.ts';

const root = path.resolve(import.meta.dirname, '..');
const pub = (name) => path.join(root, 'public', name);
const font = fs.readFileSync(pub('fonts/anybody.woff2')).toString('base64');
const [paper, ink, hot] = ['#cddbc8', '#0b1f1a', '#ff5a1f'];

// The established mark, on the site's colours.
const mark = (inset) => `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" fill="${ink}"/><g transform="translate(16 16) scale(${inset}) translate(-16 -15.4)" fill="none" stroke-width="3" stroke-linecap="round"><path d="M9.2 22.8a9.6 9.6 0 1 1 13.6 0" stroke="#4a6158"/><path d="M9.2 22.8a9.6 9.6 0 0 1 9.1-16.2" stroke="${paper}"/><path d="M21.4 6.9v7.4" stroke="${hot}"/></g></svg>`;
fs.writeFileSync(pub('favicon.svg'), mark(1.12));

// Proposed alternative only: calls queueing up against a limit. Not used anywhere in the product.
const strokes = [[2, 4.6], [8.2, 3.6], [13.2, 2.6], [17, 1.7], [19.8, 1]];
const proposed = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">${strokes.map(([x, w]) => `<rect x="${x}" y="6" width="${w}" height="20" fill="${ink}"/>`).join('')}<rect x="22" y="2" width="6" height="28" fill="${hot}"/></svg>`;
fs.writeFileSync(path.join(root, 'docs/proposed-mark.svg'), `${proposed}\n`);

const browser = await chromium.launch();
const page = await browser.newPage();
for (const [name, size] of [['favicon-32.png', 32], ['apple-touch-icon.png', 180], ['icon-192.png', 192], ['icon-512.png', 512]]) {
  await page.setViewportSize({ width: size, height: size });
  await page.setContent(`<style>body{margin:0}svg{display:block;width:${size}px}</style>${mark(size > 100 ? 0.92 : 1.12)}`);
  await page.screenshot({ path: pub(name) });
}

const line = (text, ramp, trim = 0) => {
  const fit = fitLine(text, 838 / 208 + trim, ramp);
  return `<div>${[...text].map((c, i) => `<span style="font-stretch:${fit.widths[i]}%;margin-right:${i < text.length - 1 ? fit.tracking : 0}em">${c}</span>`).join('')}</div>`;
};
await page.setViewportSize({ width: 1200, height: 630 });
await page.setContent(`<style>
@font-face{font-family:A;src:url(data:font/woff2;base64,${font});font-weight:100 900;font-stretch:50% 150%}
body{margin:0;width:1200px;height:630px;background:linear-gradient(90deg,${paper} 880px,${ink} 0 896px,${hot} 0);color:${ink};font:900 208px/.77 A;position:relative;overflow:hidden}
main{position:absolute;left:28px;top:20px;white-space:pre}span{display:inline-block;white-space:pre}
i{position:absolute;bottom:0;height:74px;width:80px;border:2px solid ${ink};border-bottom:0;background:repeating-linear-gradient(-45deg,${ink} 0 2px,transparent 2px 6px)}
p{position:absolute;margin:0;left:922px;right:24px;font:800 33px/1.04 A;font-stretch:76%}
</style><main>${line('SPEND', 85)}${line('UP TO', 85)}${line('HERE', 48, 0.055)}</main>${Array.from({ length: 10 }, (_, i) => `<i style="left:${36 + i * 84.4}px"></i>`).join('')}
<p style="top:32px">Budgets for AI calls that refuse, not report.</p><p style="bottom:26px">UsageGate<br><small style="font-size:24px">Open source, self-hosted, no proxy</small></p>`);
await page.evaluate(() => document.fonts.ready);
await page.screenshot({ path: pub('social.png') });
await browser.close();

fs.writeFileSync(pub('site.webmanifest'), `${JSON.stringify({
  name: 'UsageGate', short_name: 'UsageGate', start_url: '/', display: 'browser', background_color: paper, theme_color: paper,
  icons: [192, 512].map((s) => ({ src: `/icon-${s}.png`, sizes: `${s}x${s}`, type: 'image/png' })),
}, null, 2)}\n`);
