// Lab measurements of the built site: transfer, LCP, CLS and main-thread blocking. Usage: node scripts/measure.mjs [baseUrl]
import { chromium } from 'playwright';

const base = process.argv[2] ?? 'http://localhost:4321';
const browser = await chromium.launch();
const profiles = [
  ['desktop, no throttling', { width: 1440, height: 900 }, null],
  ['phone, 1.6 Mbps, 150 ms RTT, 4x CPU', { width: 390, height: 844 }, { latency: 150, down: 1.6e6 / 8, cpu: 4 }],
];
for (const [label, viewport, slow] of profiles) {
  const runs = [];
  for (let i = 0; i < 5; i += 1) {
    const context = await browser.newContext({ viewport });
    const page = await context.newPage();
    const cdp = await context.newCDPSession(page);
    await cdp.send('Network.enable');
    let bytes = 0;
    let requests = 0;
    cdp.on('Network.loadingFinished', (e) => { bytes += e.encodedDataLength; requests += 1; });
    if (slow) {
      await cdp.send('Network.emulateNetworkConditions', { offline: false, latency: slow.latency, downloadThroughput: slow.down, uploadThroughput: slow.down });
      await cdp.send('Emulation.setCPUThrottlingRate', { rate: slow.cpu });
    }
    await page.addInitScript(() => {
      window.m = { lcp: 0, cls: 0, tbt: 0 };
      new PerformanceObserver((l) => l.getEntries().forEach((e) => { window.m.lcp = e.startTime; })).observe({ type: 'largest-contentful-paint', buffered: true });
      new PerformanceObserver((l) => l.getEntries().forEach((e) => { if (!e.hadRecentInput) window.m.cls += e.value; })).observe({ type: 'layout-shift', buffered: true });
      new PerformanceObserver((l) => l.getEntries().forEach((e) => { window.m.tbt += Math.max(0, e.duration - 50); })).observe({ type: 'longtask', buffered: true });
    });
    await page.goto(base, { waitUntil: 'networkidle' });
    await page.waitForTimeout(2500);
    const fcp = await page.evaluate(() => performance.getEntriesByName('first-contentful-paint')[0]?.startTime ?? 0);
    runs.push({ ...(await page.evaluate(() => window.m)), fcp, kb: bytes / 1024, requests });
    await context.close();
  }
  const median = (key) => runs.map((r) => r[key]).sort((a, b) => a - b)[2];
  console.log(`${label}: FCP ${median('fcp').toFixed(0)} ms, LCP ${median('lcp').toFixed(0)} ms, CLS ${median('cls').toFixed(3)}, blocking ${median('tbt').toFixed(0)} ms, ${median('kb').toFixed(0)} KB in ${median('requests')} requests (median of 5)`);
}
await browser.close();
