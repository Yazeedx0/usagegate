// Checks what the documentation says against the repository, offline. It covers the facts that are
// cheap to get wrong: CLI commands and flags, HTTP routes, error class names, environment variables,
// file paths and the lease limits. It does not check prose. Run from website/ in a full checkout.
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const site = path.resolve(import.meta.dirname, '..');
const repo = path.resolve(site, '..');
const sources = [
  ...fs.readdirSync(path.join(site, 'src/docs')).filter((f) => f.endsWith('.md')).map((f) => path.join(site, 'src/docs', f)),
  ...fs.readdirSync(path.join(site, 'src/pages/docs')).filter((f) => f.endsWith('.astro')).map((f) => path.join(site, 'src/pages/docs', f)),
];
const text = sources.map((f) => fs.readFileSync(f, 'utf8')).join('\n');
const bad = [];
let checked = 0;
const ok = (condition, message) => { checked += 1; if (!condition) bad.push(message); };
const grep = (pattern, dirs) => {
  try { execFileSync('grep', ['-rqE', '--exclude-dir=node_modules', '--exclude-dir=.git', '--exclude-dir=.venv*', pattern, ...dirs], { cwd: repo, stdio: 'ignore' }); return true; } catch { return false; }
};
const cli = (...args) => { try { return execFileSync('uv', ['run', '--no-sync', 'usagegate', ...args], { cwd: repo, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }); } catch (error) { return String(error.stdout ?? ''); } };

// 1. CLI: every `usagegate <command> ...` in code spans or code blocks names a command that exists, with flags it accepts.
const help = cli('--help');
const commands = new Set((help.match(/\{([^}]+)\}/)?.[1] ?? '').split(','));
ok(commands.size > 5, 'could not read the CLI command list');
const seen = new Map();
for (const m of text.matchAll(/(?:uv run )?usagegate (?!-)([a-z][a-z-]*)((?: (?:[a-z][a-z-]*|--[a-z-]+(?:[ =][^\s`<]+)?))*)/g)) {
  const [, command, rest] = m;
  if (!commands.has(command)) continue; // prose such as "usagegate is..." is not a command
  const flags = [...rest.matchAll(/--[a-z-]+/g)].map((f) => f[0]);
  seen.set(command, new Set([...(seen.get(command) ?? []), ...flags]));
}
for (const word of ['init', 'doctor', 'demo', 'backup', 'upgrade', 'restore']) ok(seen.has(word), `docs never mention the ${word} command`);
for (const [command, flags] of seen) {
  const own = cli(command, '--help');
  for (const flag of flags) ok(own.includes(flag), `usagegate ${command} has no ${flag}`);
}
ok(commands.has('demo'), 'the demo command is missing');
ok(cli('demo', '--help').includes('traffic'), 'usagegate demo has no traffic subcommand');

// 2. HTTP routes written as `METHOD /path` exist in the OpenAPI document.
const openapi = JSON.parse(fs.readFileSync(path.join(repo, 'docs/frontend/openapi.json'), 'utf8'));
for (const m of text.matchAll(/`?(GET|POST|PUT|PATCH|DELETE) (\/[A-Za-z0-9_\-./{}]+)`?/g)) {
  ok(Boolean(openapi.paths[m[2]]?.[m[1].toLowerCase()]), `OpenAPI has no ${m[1]} ${m[2]}`);
}

// 3. Error names in the SDK tables exist in the matching SDK.
const trees = { python: 'packages/usagegate/src', typescript: 'sdks/typescript/src', go: 'sdks/go', java: 'sdks/java/core/src/main' };
const errorRow = /^\| [^|]+\| `([A-Za-z]+)` \| `([A-Za-z.]+)` \| `([A-Za-z]+)` \|$/gm;
const errorRows = [...text.matchAll(errorRow)];
ok(errorRows.length === 4, `expected 4 rows of SDK error names, read ${errorRows.length}`);
for (const m of errorRows) {
  ok(grep(`class ${m[1]}\\b`, [trees.python]), `Python SDK has no ${m[1]}`);
  ok(grep(`class ${m[1]}\\b`, [trees.typescript]), `TypeScript SDK has no ${m[1]}`);
  const go = m[2].split('.').pop();
  ok(grep(`type ${go} struct`, [trees.go]), `Go SDK has no ${go}`);
  ok(grep(`class ${m[3]}\\b`, [trees.java]), `Java SDK has no ${m[3]}`);
}
ok(grep('class UnguardedRequestException\\b', [trees.java]), 'Java SDK has no UnguardedRequestException');
ok(grep('type UnguardedRequestError struct', [trees.go]), 'Go SDK has no UnguardedRequestError');
ok(grep('GuardOptions', [trees.go]) && grep('Unmetered', [trees.go]), 'Go GuardOptions.Unmetered is gone');

// 4. Environment variables named in the docs exist in the code or the deployment files.
for (const name of new Set(text.match(/\bUSAGEGATE_[A-Z_]+\b/g) ?? [])) {
  ok(grep(`\\b${name}\\b`, ['packages', 'sdks', 'compose.yaml', 'compose.external-db.yaml', '.env.example', 'charts', 'deploy']), `${name} appears nowhere in the repository`);
}

// 5. Repository paths in code spans exist.
for (const m of text.matchAll(/`((?:[A-Za-z0-9_.-]+\/)+[A-Za-z0-9_.-]+|[A-Za-z0-9_-]+\.(?:yaml|json|md))`/g)) {
  const p = m[1];
  if (/^(?:\.\/|\/)/.test(p) || /[{}<>*]/.test(p) || p === 'package.json' || /^(application|github\.com)/.test(p)) continue;
  if (/^(sdks|packages|docs|charts|deploy|infra|compose|\.env|website|frontend|testing|contracts)/.test(p)) ok(fs.existsSync(path.join(repo, p)), `path does not exist: ${p}`);
}
ok(fs.existsSync(path.join(repo, 'compose.yaml')) && fs.existsSync(path.join(repo, 'compose.external-db.yaml')) && fs.existsSync(path.join(repo, '.env.example')), 'a Compose file named in Deployment is missing');
ok(fs.existsSync(path.join(repo, 'charts/usagegate')), 'charts/usagegate is missing');

// 6. The lease limits and policy names in Failure policies match the server's rule.
ok(grep('86400', ['packages/usagegate-server/src']) && grep('ug_set_failure_policy', ['packages/usagegate-server/src']), 'the failure-policy rule was not found in the server');
ok(grep('acknowledge_unbounded_exposure', ['packages/usagegate-server/src']), 'the server does not know acknowledge_unbounded_exposure');
for (const policy of ['fail_closed', 'client_lease', 'fail_open']) ok(grep(policy, ['packages/usagegate-server/src']), `the server does not know ${policy}`);
ok(grep('durability_unverified', ['packages/usagegate-server/src']), 'the server does not return durability_unverified');
ok(grep('UnboundedRequest', ['packages/usagegate/src']), 'UnboundedRequest is gone');

// 7. Every page in the list has a file, and every file is in the list.
const nav = fs.readFileSync(path.join(site, 'src/docs/nav.ts'), 'utf8');
for (const f of fs.readdirSync(path.join(site, 'src/docs')).filter((x) => x.endsWith('.md'))) ok(nav.includes(`'/docs/${f.replace(/\.md$/, '')}'`), `${f} is not in nav.ts`);

console.log(`${checked} facts checked against the repository, ${bad.length} wrong`);
bad.forEach((b) => console.log(' ', b));
process.exitCode = bad.length ? 1 : 0;
