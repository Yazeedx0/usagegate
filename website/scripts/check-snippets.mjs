// Verifies every code sample on the site against the SDKs in this repository.
//   Python: strict mypy in the workspace environment, plus the bound the SDK would reserve.
//   TypeScript: tsc against sdks/typescript (needs `npm ci && npm run build` there first).
//   Go: `go vet` against sdks/go and the official provider modules, in the pinned golang container
//       (needs Docker; pass --skip-go to leave it out, which this script then reports as skipped).
// Nothing is sent to a provider.
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const site = path.resolve(import.meta.dirname, '..');
const repo = path.resolve(site, '..');
const sdk = path.join(repo, 'sdks/typescript');
const temp = fs.mkdtempSync(path.join(os.tmpdir(), 'ug-snippets-'));
const run = (command, args, cwd) => execFileSync(command, args, { cwd, stdio: 'inherit' });

try {
  const snippets = path.join(site, 'src/snippets');
  const python = fs.readdirSync(snippets).filter((f) => f.endsWith('.py'));
  // Copied under non-conflicting names: openai.py would shadow the package it imports.
  for (const file of python) fs.copyFileSync(path.join(snippets, file), path.join(temp, `sample_${file}`));
  for (const file of python) run('uv', ['run', '--no-sync', 'mypy', '--strict', path.join(temp, `sample_${file}`)], repo);

  run('uv', ['run', '--no-sync', 'python', '-I', '-c', `
import usagegate_core, usagegate, tempfile
ug = usagegate.Client(server_url="http://127.0.0.1:9", api_key="unused", spool_dir=tempfile.mkdtemp())
chat = [{"role": "user", "content": "Explain compound interest."}]
for args in (
    ("openai", "chat.completions", {"model": "gpt-4o-mini", "max_tokens": 256, "messages": chat}),
    ("anthropic", "messages", {"model": "claude-haiku-4-5", "max_tokens": 256, "messages": chat}),
):
    print(args[0], ug.quote(*args).hold_nano, "nano held")
`], repo);

  for (const file of fs.readdirSync(snippets).filter((f) => f.endsWith('.ts'))) {
    fs.copyFileSync(path.join(snippets, file), path.join(temp, file));
  }
  fs.writeFileSync(path.join(temp, 'package.json'), '{"type":"module"}');
  fs.mkdirSync(path.join(temp, 'node_modules'), { recursive: true });
  fs.symlinkSync(sdk, path.join(temp, 'node_modules/usagegate-sdk'));
  for (const name of ['openai', '@anthropic-ai', '@google', '@types']) {
    fs.symlinkSync(path.join(sdk, 'node_modules', name), path.join(temp, 'node_modules', name));
  }
  fs.writeFileSync(path.join(temp, 'tsconfig.json'), JSON.stringify({
    compilerOptions: { strict: true, noEmit: true, module: 'nodenext', moduleResolution: 'nodenext', target: 'es2023', types: ['node'], skipLibCheck: true },
    include: ['*.ts'],
  }));
  run(path.join(site, 'node_modules/.bin/tsc'), ['-p', temp], temp);
  if (process.argv.includes('--skip-go')) {
    console.log('Python and TypeScript snippets check against the repository SDKs. Go snippets were SKIPPED (--skip-go).');
  } else {
    // sdks/go/examples already pins the provider modules and replaces the SDK modules with the local tree.
    // The container gets the repository read-only; the samples are copied into a scratch copy of examples.
    const script = [
      'set -eu',
      'cp -r /repo/sdks/go/examples /tmp/ex && cd /tmp/ex',
      'sed -i "s#=> \\.\\./\\$#=> /repo/sdks/go#; s#=> \\.\\./uganthropic#=> /repo/sdks/go/uganthropic#; s#=> \\.\\./ugopenai#=> /repo/sdks/go/ugopenai#" go.mod',
      'for f in /snip/*.go; do n=$(basename "$f" .go); mkdir -p "site_$n"; cp "$f" "site_$n/main.go"; done',
      'go vet ./site_*',
    ].join('\n');
    run('docker', ['run', '--rm', '--cpus', '2', '-m', '3g', '-v', `${repo}:/repo:ro`, '-v', `${snippets}:/snip:ro`,
      '-v', 'usagegate-go-cache:/go', '-v', 'usagegate-go-build:/root/.cache/go-build', '-w', '/tmp', `golang:${process.env.GO_VERSION ?? '1.27'}`, 'sh', '-c', script], repo);
    console.log('All snippets check against the repository SDKs, Go included.');
  }
} finally {
  fs.rmSync(temp, { recursive: true, force: true });
}
