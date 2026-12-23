import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

const packageDir = fileURLToPath(new URL('..', import.meta.url));
const work = mkdtempSync(join(tmpdir(), 'ug-consumer-'));
try {
  const packed = execFileSync('npm', ['pack', '--json', '--pack-destination', work], {
    cwd: packageDir,
    encoding: 'utf8',
  });
  const info = JSON.parse(packed)[0];
  const tarball = join(work, info.filename);
  console.log(
    `packed ${info.filename}: ${info.size} bytes unpacked, ${info.unpackedSize} bytes installed`,
  );
  for (const name of ['index.js', 'index.cjs', 'index.d.ts', 'index.d.cts', 'worker.js', 'worker.cjs', 'openai.js', 'vercel.js', 'management.js']) {
    if (!info.files.some((entry) => entry.path === `dist/${name}`)) {
      throw new Error(`missing packed dist/${name}`);
    }
  }
  const data = info.files.map((entry) => entry.path).filter((path) => path.startsWith('data/'));
  const wanted = ['data/NOTICE', 'data/non_billable_registry.json', 'data/provider_capabilities.json'];
  if (JSON.stringify(data.sort()) !== JSON.stringify(wanted)) {
    throw new Error(`unexpected packed data (prices belong to the server): ${data.join(', ')}`);
  }
  if (info.dependencies && Object.keys(info.dependencies).length > 0) {
    throw new Error(`unexpected runtime dependencies: ${JSON.stringify(info.dependencies)}`);
  }

  const consumer = join(work, 'consumer');
  execFileSync('mkdir', ['-p', consumer]);
  writeFileSync(
    join(consumer, 'package.json'),
    JSON.stringify({ name: 'ug-consumer-check', private: true, type: 'module' }, null, 2),
  );
  execFileSync('npm', ['install', '--no-audit', '--no-fund', '--ignore-scripts', tarball], {
    cwd: consumer,
    stdio: 'pipe',
  });

  const smoke = `
import { createServer } from 'node:http';
import { gunzipSync } from 'node:zlib';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { UsageGateClient, Bound, UsageRecord, formatUsd, nanoFromUsd } from 'usagegate-sdk';
import { openai } from 'usagegate-sdk/openai';
import { usagegateMiddleware } from 'usagegate-sdk/vercel';
import { ManagementClient } from 'usagegate-sdk/management';

const admissions = [];
const facts = [];
const server = createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(Buffer.from(chunk));
  const raw = Buffer.concat(chunks);
  if (req.url === '/v1/admissions') {
    const body = JSON.parse(raw.toString());
    admissions.push(body);
    res.writeHead(200, { 'usagegate-contracts': 'measurement=1, report=1' });
    res.end(JSON.stringify({
      reservation_id: body.reservation_id,
      decision: 'admitted',
      state: 'HELD',
      hold_nano: body.bound_nano,
      deadline: new Date(Date.now() + 600000).toISOString(),
      denied_node: null,
      denied_reason: null,
      replay: false,
    }));
  } else if (req.url === '/v1/ingest') {
    const body = req.headers['content-encoding'] === 'gzip' ? gunzipSync(raw) : raw;
    const batch = JSON.parse(body.toString());
    facts.push(...batch);
    const last = batch[batch.length - 1];
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ instance_id: last.instance_id, local_seq: last.local_seq }));
  } else {
    res.writeHead(404);
    res.end();
  }
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const url = 'http://127.0.0.1:' + server.address().port;
const spool = mkdtempSync(join(tmpdir(), 'ug-consumer-spool-'));
const client = new UsageGateClient({ serverUrl: url, apiKey: 'k', spoolDir: spool, ship: true });
const bound = Bound.manual({ nano: 1000000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' });
const reservation = client.reserve(bound, { tags: { consumer: 'esm' }, customer: 'cust-consumer' });
await reservation.open();
await reservation.run(async () => 'ok');
await reservation.settle(new UsageRecord({
  provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini', status: 'complete',
  confirmed: { 'input.text': 10, 'output.text': 5 }, attributes: { service_tier: 'default' }, source: 'response',
}));
if (!(await client.flush(3000))) throw new Error('flush failed');
await client.close(1000);
server.close();
rmSync(spool, { recursive: true, force: true });
if (admissions[0].customer !== 'cust-consumer') throw new Error('customer missing');
if (!facts.some((fact) => fact.kind === 'attempt_finished' && fact.outcome === 'exact')) throw new Error('missing facts');
if (formatUsd(1234567890n, 2) !== '$1.23') throw new Error('formatUsd mismatch');
if (nanoFromUsd('0.0000000025').rounded !== 2n) throw new Error('half-even mismatch');
if (typeof openai !== 'function' || typeof usagegateMiddleware !== 'function' || typeof ManagementClient !== 'function') throw new Error('exports missing');
console.log(JSON.stringify({ mode: 'esm', admissions: admissions.length, facts: facts.length }));
`;
  writeFileSync(join(consumer, 'smoke.mjs'), smoke);
  const esm = spawnSync(process.execPath, ['smoke.mjs'], { cwd: consumer, encoding: 'utf8' });
  if (esm.status !== 0) throw new Error(`ESM consumer failed:\n${esm.stderr}\n${esm.stdout}`);
  console.log(esm.stdout.trim());

  const cjs = `
const { createServer } = require('node:http');
const { gunzipSync } = require('node:zlib');
const { mkdtempSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { UsageGateClient, Bound, UsageRecord, measureRequest } = require('usagegate-sdk');
const { openai } = require('usagegate-sdk/openai');
const { ManagementClient } = require('usagegate-sdk/management');
(async () => {
  if (typeof openai !== 'function' || typeof ManagementClient !== 'function') throw new Error('cjs exports missing');
  const measured = measureRequest('openai', 'chat.completions', {
    model: 'gpt-4o-mini', messages: [{ role: 'user', content: 'hello' }], max_tokens: 64,
  });
  if (measured.textBytes !== 9 || measured.outputCap !== 64) throw new Error('measurement mismatch');
  const facts = [];
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(Buffer.from(chunk));
    const raw = Buffer.concat(chunks);
    if (req.url === '/v1/admissions') {
      const body = JSON.parse(raw.toString());
      res.writeHead(200, { 'usagegate-contracts': 'measurement=1, report=1' });
      res.end(JSON.stringify({ reservation_id: body.reservation_id, decision: 'admitted', state: 'HELD',
        hold_nano: body.bound_nano, deadline: new Date(Date.now() + 600000).toISOString(),
        denied_node: null, denied_reason: null, replay: false }));
    } else if (req.url === '/v1/ingest') {
      const body = req.headers['content-encoding'] === 'gzip' ? gunzipSync(raw) : raw;
      const batch = JSON.parse(body.toString()); facts.push(...batch);
      const last = batch[batch.length - 1];
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ instance_id: last.instance_id, local_seq: last.local_seq }));
    }
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const spool = mkdtempSync(join(tmpdir(), 'ug-consumer-cjs-'));
  const client = new UsageGateClient({ serverUrl: 'http://127.0.0.1:' + server.address().port, apiKey: 'k', spoolDir: spool });
  const reservation = client.reserve(Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }));
  await reservation.open();
  await reservation.run(async () => 'ok');
  await reservation.settle(new UsageRecord({ provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini', status: 'complete', confirmed: { 'input.text': 1, 'output.text': 1 }, source: 'response' }));
  if (!(await client.flush(3000))) throw new Error('flush failed');
  await client.close(1000);
  server.close(); rmSync(spool, { recursive: true, force: true });
  if (!facts.length) throw new Error('no facts');
  console.log(JSON.stringify({ mode: 'cjs', facts: facts.length }));
})();
`;
  writeFileSync(join(consumer, 'smoke.cjs'), cjs);
  const cjsRun = spawnSync(process.execPath, ['smoke.cjs'], { cwd: consumer, encoding: 'utf8' });
  if (cjsRun.status !== 0) throw new Error(`CJS consumer failed:\n${cjsRun.stderr}\n${cjsRun.stdout}`);
  console.log(cjsRun.stdout.trim());
  const packageJson = JSON.parse(
    readFileSync(join(consumer, 'node_modules', 'usagegate-sdk', 'package.json'), 'utf8'),
  );
  console.log('consumer installed package version', packageJson.version, 'exports:', Object.keys(packageJson.exports).join(', '));
} finally {
  rmSync(work, { recursive: true, force: true });
}
