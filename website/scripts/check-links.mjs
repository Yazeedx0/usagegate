// Checks the built site: internal pages, files and #anchors exist, and every GitHub link names a file
// that is on origin/development (or on the ref in LINKS_REF, for a branch that is not merged yet).
// It works offline, so it cannot tell whether the repository is public.
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const site = path.resolve(import.meta.dirname, '..');
const dist = path.join(site, 'dist');
if (!fs.existsSync(dist)) throw new Error('Run `npm run build` first.');
const pages = fs.readdirSync(dist, { recursive: true }).filter((f) => f.endsWith('.html'));
const html = new Map(pages.map((f) => [f, fs.readFileSync(path.join(dist, f), 'utf8')]));
const find = (route) => [route, `${route}.html`, path.join(route, 'index.html')].map((p) => p.replace(/^\//, '') || 'index.html')
  .find((p) => fs.existsSync(path.join(dist, p)) && fs.statSync(path.join(dist, p)).isFile());
const bad = [];
const ref = process.env.LINKS_REF ?? 'origin/development';
const repoFiles = new Set();
let count = 0;
for (const [page, body] of html) {
  for (const [, url] of body.matchAll(/(?:href|src)="([^"]+)"/g)) {
    count += 1;
    const blob = url.match(/^https:\/\/github\.com\/[^/]+\/[^/]+\/(?:blob|tree)\/development\/([^#]+)/);
    if (blob) { repoFiles.add(blob[1]); continue; }
    if (/^(https?:|data:|mailto:)/.test(url)) continue;
    const [route, hash] = url.split('#');
    const target = route ? find(route) : page;
    if (!target) bad.push(`${page}: ${url}`);
    else if (hash && !html.get(target)?.includes(`id="${hash}"`)) bad.push(`${page}: ${url} (no such anchor)`);
  }
}
for (const file of repoFiles) {
  try { execFileSync('git', ['cat-file', '-e', `${ref}:${file}`], { cwd: site, stdio: 'ignore' }); } catch { bad.push(`not on ${ref}: ${file}`); }
}
console.log(`${count} links on ${html.size} pages, ${repoFiles.size} repository files, ${bad.length} broken`);
bad.forEach((b) => console.log(' ', b));
process.exitCode = bad.length ? 1 : 0;
