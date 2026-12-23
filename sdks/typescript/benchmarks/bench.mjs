import { mkdtempSync, readdirSync, rmSync, statSync, readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { gunzipSync } from 'node:zlib';
import { monitorEventLoopDelay, performance } from 'node:perf_hooks';

import { UsageGateClient, Bound } from '../dist/index.js';
import { openai } from '../dist/openai.js';

const require = createRequire(new URL('../package.json', import.meta.url));
const openaiModule = require('openai');
const OpenAI = openaiModule.default ?? openaiModule;

const N_GUARDED = 100;
const N_BASELINE = 50;
const N_STREAM = 20;

function percentile(values, p) {
  const sorted = [...values].sort((a, b) => a - b);
  const index = Math.min(sorted.length - 1, Math.floor(p * (sorted.length - 1)));
  return sorted[index];
}

function summary(values) {
  return {
    n: values.length,
    p50_ms: Number(percentile(values, 0.5).toFixed(3)),
    p95_ms: Number(percentile(values, 0.95).toFixed(3)),
    p99_ms: Number(percentile(values, 0.99).toFixed(3)),
    max_ms: Number(Math.max(...values).toFixed(3)),
  };
}

function directoryBytes(path) {
  let total = 0;
  for (const name of readdirSync(path)) {
    const child = join(path, name);
    const stat = statSync(child);
    total += stat.isDirectory() ? directoryBytes(child) : stat.size;
  }
  return total;
}

let ingestRequests = 0;
let ingestFacts = 0;
let admissionBytes = 0;
let reportBytes = 0;

const server = createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(Buffer.from(chunk));
  const raw = Buffer.concat(chunks);
  if (req.url === '/v1/admissions') {
    const body = JSON.parse(raw.toString('utf8'));
    admissionBytes = raw.length;
    res.writeHead(200, {
      'content-type': 'application/json',
      'usagegate-contracts': 'measurement=1, report=1',
    });
    res.end(
      JSON.stringify({
        reservation_id: body.reservation_id,
        decision: 'admitted',
        state: 'HELD',
        hold_nano: body.bound_nano ?? 1_000_000,
        bound_nano: body.bound_nano ?? 1_000_000,
        bound_quality: body.bound_quality ?? 'provisional',
        reasons: [],
        rates: null,
        deadline: new Date(Date.now() + 600_000).toISOString(),
        denied_node: null,
        denied_reason: null,
        replay: false,
      }),
    );
    return;
  }
  if (req.url === '/v1/ingest') {
    ingestRequests += 1;
    const body = req.headers['content-encoding'] === 'gzip' ? gunzipSync(raw) : raw;
    const batch = JSON.parse(body.toString('utf8'));
    ingestFacts += batch.length;
    const finished = batch.find((fact) => fact.kind === 'attempt_finished');
    if (finished) reportBytes = JSON.stringify(finished).length;
    const last = batch[batch.length - 1];
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ instance_id: last.instance_id, local_seq: last.local_seq }));
    return;
  }
  if (req.url === '/v1/chat/completions') {
    const body = JSON.parse(raw.toString('utf8'));
    if (body.stream === true) {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      for (let i = 0; i < 100; i += 1) {
        res.write(
          `data: ${JSON.stringify({
            id: 'chunk',
            object: 'chat.completion.chunk',
            created: 0,
            model: 'gpt-4o-mini',
            service_tier: 'default',
            choices: [{ index: 0, delta: { content: 'x' }, finish_reason: null }],
            usage: null,
          })}\n\n`,
        );
      }
      res.write(
        `data: ${JSON.stringify({
          id: 'chunk',
          object: 'chat.completion.chunk',
          created: 0,
          model: 'gpt-4o-mini',
          service_tier: 'default',
          choices: [],
          usage: {
            prompt_tokens: 20,
            completion_tokens: 100,
            total_tokens: 120,
            prompt_tokens_details: { cached_tokens: 0 },
            completion_tokens_details: { reasoning_tokens: 0 },
          },
        })}\n\n`,
      );
      res.write('data: [DONE]\n\n');
      res.end();
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(
      JSON.stringify({
        id: 'completion',
        object: 'chat.completion',
        created: 0,
        model: 'gpt-4o-mini',
        service_tier: 'default',
        choices: [{ index: 0, message: { role: 'assistant', content: 'ok' }, finish_reason: 'stop' }],
        usage: {
          prompt_tokens: 20,
          completion_tokens: 5,
          total_tokens: 25,
          prompt_tokens_details: { cached_tokens: 0 },
          completion_tokens_details: { reasoning_tokens: 0 },
        },
      }),
    );
    return;
  }
  res.writeHead(404);
  res.end();
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const baseUrl = `http://127.0.0.1:${server.address().port}`;
const spools = [];
const temporarySpool = (prefix) => {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  spools.push(dir);
  return dir;
};

const bound = Bound.manual({
  nano: 1_000_000n,
  provider: 'openai',
  api: 'chat.completions',
  model: 'gpt-4o-mini',
});
const request = {
  model: 'gpt-4o-mini',
  messages: [{ role: 'user', content: 'hello' }],
  max_tokens: 64,
};

const results = {};

// 1. SDK initialization (client construction + worker/sqlite start).
{
  const samples = [];
  for (let i = 0; i < 20; i += 1) {
    const spool = temporarySpool('ug-bench-init-');
    const start = performance.now();
    const client = new UsageGateClient({
      serverUrl: baseUrl,
      apiKey: 'k',
      spoolDir: spool,
      ship: false,
    });
    await client.start();
    samples.push(performance.now() - start);
    await client.close(1000);
  }
  results.initialization = summary(samples);
}

// 2. Admission overhead and durable write overhead (shipper off eliminates background noise).
{
  const client = new UsageGateClient({
    serverUrl: baseUrl,
    apiKey: 'k',
    spoolDir: temporarySpool('ug-bench-admit-'),
    ship: false,
  });
  await client.start();
  const admissionSamples = [];
  const durableSamples = [];
  for (let i = 0; i < N_GUARDED; i += 1) {
    const reservation = client.reserve(bound, { tags: { bench: 'admission' } });
    let start = performance.now();
    await reservation.open();
    admissionSamples.push(performance.now() - start);
    start = performance.now();
    await reservation.run(async () => 'ok', { maxRetries: 0 });
    durableSamples.push(performance.now() - start);
    await reservation.close();
  }
  await client.close(1000);
  results.admission_overhead = summary(admissionSamples);
  results.durable_write_overhead = summary(durableSamples);
}

// 3. Guarded call vs direct provider SDK call + event-loop delay.
{
  const directClient = new OpenAI({ apiKey: 'k', baseURL: `${baseUrl}/v1`, maxRetries: 0 });
  const directSamples = [];
  for (let i = 0; i < 5; i += 1) {
    await directClient.chat.completions.create(request);
  }
  for (let i = 0; i < N_BASELINE; i += 1) {
    const start = performance.now();
    await directClient.chat.completions.create(request);
    directSamples.push(performance.now() - start);
  }
  const client = new UsageGateClient({
    serverUrl: baseUrl,
    apiKey: 'k',
    spoolDir: temporarySpool('ug-bench-guarded-'),
  });
  const calls = openai(client);
  for (let i = 0; i < 5; i += 1) {
    await calls.chat(directClient, request);
  }
  await client.flush(5000);
  const histogram = monitorEventLoopDelay({ resolution: 1 });
  histogram.enable();
  const guardedSamples = [];
  for (let i = 0; i < N_GUARDED; i += 1) {
    const start = performance.now();
    await calls.chat(directClient, request, { tags: { bench: 'guarded' } });
    guardedSamples.push(performance.now() - start);
  }
  histogram.disable();
  const flushed = await client.flush(10_000);
  await client.close(5000);
  results.direct_provider = summary(directSamples);
  results.guarded_call = summary(guardedSamples);
  results.guarded_added_p50_ms = Number(
    (results.guarded_call.p50_ms - results.direct_provider.p50_ms).toFixed(3),
  );
  results.guarded_added_p99_ms = Number(
    (results.guarded_call.p99_ms - results.direct_provider.p99_ms).toFixed(3),
  );
  results.event_loop_delay_ms = {
    p50: Number((histogram.percentile(50) / 1e6).toFixed(3)),
    p99: Number((histogram.percentile(99) / 1e6).toFixed(3)),
    max: Number((histogram.max / 1e6).toFixed(3)),
  };
  results.guarded_flushed = flushed;
  // Of the last guarded call, before compression.
  results.payload_bytes = { admission: admissionBytes, attempt_finished: reportBytes };
}

// 4. Streaming overhead (100 chunks) guarded vs direct.
{
  const directClient = new OpenAI({ apiKey: 'k', baseURL: `${baseUrl}/v1`, maxRetries: 0 });
  const directSamples = [];
  for (let i = 0; i < N_STREAM; i += 1) {
    const start = performance.now();
    const stream = await directClient.chat.completions.create({ ...request, stream: true });
    for await (const chunk of stream) void chunk;
    directSamples.push(performance.now() - start);
  }
  const client = new UsageGateClient({
    serverUrl: baseUrl,
    apiKey: 'k',
    spoolDir: temporarySpool('ug-bench-stream-'),
  });
  const calls = openai(client);
  const guardedSamples = [];
  for (let i = 0; i < N_STREAM; i += 1) {
    const start = performance.now();
    const stream = await calls.chatStream(directClient, request);
    for await (const chunk of stream) void chunk;
    await stream.close();
    guardedSamples.push(performance.now() - start);
  }
  await client.flush(10_000);
  await client.close(5000);
  results.direct_stream = summary(directSamples);
  results.guarded_stream = summary(guardedSamples);
  results.stream_added_p50_ms = Number(
    (results.guarded_stream.p50_ms - results.direct_stream.p50_ms).toFixed(3),
  );
}

// 5. Background shipping throughput (300 abandoned-reservation facts) and crash-adoption path.
{
  const spool = temporarySpool('ug-bench-ship-');
  const producer = new UsageGateClient({
    serverUrl: baseUrl,
    apiKey: 'k',
    spoolDir: spool,
    ship: false,
  });
  await producer.start();
  for (let i = 0; i < 300; i += 1) {
    const reservation = producer.reserve(bound);
    await reservation.open();
    await reservation.release();
  }
  await producer.close(1000);
  const beforeFacts = ingestFacts;
  const beforeRequests = ingestRequests;
  const consumer = new UsageGateClient({ serverUrl: baseUrl, apiKey: 'k', spoolDir: spool });
  const start = performance.now();
  await consumer.start();
  const flushed = await consumer.flush(15_000);
  const elapsed = performance.now() - start;
  await consumer.close(2000);
  const shippedFacts = ingestFacts - beforeFacts;
  results.background_shipping = {
    facts: shippedFacts,
    ingest_requests: ingestRequests - beforeRequests,
    elapsed_ms: Number(elapsed.toFixed(3)),
    facts_per_second: Number(((shippedFacts / elapsed) * 1000).toFixed(0)),
    flushed,
  };
}

// 6. Memory delta across a client and 100 guarded calls (run with --expose-gc for stability).
{
  if (typeof global.gc === 'function') global.gc();
  const before = process.memoryUsage();
  const client = new UsageGateClient({
    serverUrl: baseUrl,
    apiKey: 'k',
    spoolDir: temporarySpool('ug-bench-memory-'),
  });
  const directClient = new OpenAI({ apiKey: 'k', baseURL: `${baseUrl}/v1`, maxRetries: 0 });
  const calls = openai(client);
  for (let i = 0; i < 100; i += 1) {
    await calls.chat(directClient, request);
  }
  await client.flush(10_000);
  if (typeof global.gc === 'function') global.gc(); // what is kept, not what is not collected yet
  const during = process.memoryUsage();
  await client.close(5000);
  if (typeof global.gc === 'function') global.gc();
  const after = process.memoryUsage();
  results.memory = {
    rss_delta_mb: Number(((during.rss - before.rss) / (1024 * 1024)).toFixed(2)),
    heap_used_delta_mb: Number(((during.heapUsed - before.heapUsed) / (1024 * 1024)).toFixed(2)),
    rss_after_close_delta_mb: Number(((after.rss - before.rss) / (1024 * 1024)).toFixed(2)),
  };
}

// 7. Package / dependency footprint.
{
  const packageJson = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
  // Only what is published: the "files" of package.json.
  const published = (top) =>
    packageJson.files
      .filter((name) => name.split('/')[0] === top)
      .map((name) => join(new URL('..', import.meta.url).pathname, name))
      .reduce((sum, path) => sum + (statSync(path).isDirectory() ? directoryBytes(path) : statSync(path).size), 0);
  const distSize = published('dist');
  const dataSize = published('data');
  results.package = {
    runtime_dependencies: Object.keys(packageJson.dependencies ?? {}).length,
    dist_bytes: distSize,
    data_bytes: dataSize,
    dist_plus_data_mb: Number(((distSize + dataSize) / (1024 * 1024)).toFixed(2)),
  };
}

server.close();
for (const dir of spools) rmSync(dir, { recursive: true, force: true });
console.log(JSON.stringify(results, null, 2));
