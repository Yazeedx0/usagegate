import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';

import { createRequire } from 'node:module';

const requireFromSdk = createRequire(new URL('../../sdks/typescript/package.json', import.meta.url));
const anthropicModule = requireFromSdk('@anthropic-ai/sdk');
const Anthropic = anthropicModule.default ?? anthropicModule;

const dist = new URL('../../sdks/typescript/dist/index.js', import.meta.url).href;
const {
  AdmissionClient,
  AdmissionRequest,
  Bound,
  EnforcementUnavailable,
  Fact,
  BudgetExceeded,
  UsageRecord,
  UsageGateClient,
} = await import(dist);
const { openai } = await import(new URL('../../sdks/typescript/dist/openai.js', import.meta.url).href);
const { anthropic } = await import(new URL('../../sdks/typescript/dist/anthropic.js', import.meta.url).href);

const args = JSON.parse(process.argv[2] ?? '{}');
const mode = args.mode;

function emit(value) {
  process.stdout.write(JSON.stringify(value) + '\n');
}

async function makeClient(options = {}) {
  return new UsageGateClient({
    serverUrl: args.serverUrl,
    apiKey: args.apiKey,
    spoolDir: options.spoolDir ?? args.spoolDir,
    ship: options.ship ?? args.ship ?? true,
    admissionTimeoutMs: args.admissionTimeoutMs ?? 5000,
    requestTimeoutMs: 5000,
    ...(options.tags ? { tags: options.tags } : {}),
    clientLeases: args.clientLeases ?? false,
    failOpen: args.failOpen ?? false,
    ...(options.onError ? { onError: options.onError } : {}),
  });
}

if (mode === 'burst') {
  const client = await makeClient();
  const count = Number(args.count ?? 1);
  const nano = BigInt(args.nano ?? '1000000000');
  const bound = Bound.manual({
    nano,
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
  });
  const rl = createInterface({ input: process.stdin });
  const lines = rl[Symbol.asyncIterator]();
  const waitLine = async () => {
    const next = await lines.next();
    return next.done ? null : String(next.value).trim();
  };
  emit({ awaitingStart: true });
  await waitLine(); // start
  const reservations = [];
  const outcomes = await Promise.all(
    Array.from({ length: count }, async (_, index) => {
      const reservation = client.reserve(bound, {
        tags: { ...(args.tags ?? {}), worker: 'ts', index: String(index) },
        ...(args.customer ? { customer: args.customer } : {}),
      });
      try {
        await reservation.open();
        reservations.push(reservation);
        return { outcome: 'admitted', id: reservation.reservationId };
      } catch (error) {
        if (error instanceof BudgetExceeded) {
          return {
            outcome: 'denied',
            id: reservation.reservationId,
            reason: error.reason,
            node: error.node,
          };
        }
        return {
          outcome: 'error',
          id: reservation.reservationId,
          error: error instanceof Error ? `${error.name}: ${error.message}` : String(error),
        };
      }
    }),
  );
  emit({
    ready: true,
    admitted: reservations.length,
    denied: outcomes.filter((item) => item.outcome === 'denied').length,
    deniedEntries: outcomes.filter((item) => item.outcome === 'denied'),
    errors: outcomes.filter((item) => item.outcome === 'error'),
    ids: reservations.map((reservation) => reservation.reservationId),
  });
  await waitLine(); // release
  for (const reservation of reservations) {
    await reservation.release().catch(() => undefined);
  }
  const flushed = await client.flush(15000);
  await client.close(5000);
  emit({ released: true, flushed });
  process.exit(0);
} else if (mode === 'settle') {
  let errorCount = 0;
  const client = await makeClient({
    onError: (error) => {
      errorCount += 1;
      process.stderr.write(`onError: ${error.message}\n`);
    },
  });
  const count = Number(args.count ?? 1);
  const nano = BigInt(args.nano ?? '1000000000');
  const bound = Bound.manual({
    nano,
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
  });
  const ids = [];
  for (let i = 0; i < count; i += 1) {
    const reservation = client.reserve(bound, {
      tags: { ...(args.tags ?? {}), worker: 'ts', index: String(i) },
      ...(args.customer ? { customer: args.customer } : {}),
    });
    await reservation.open();
    await reservation.run(async () => 'ok');
    const usage = new UsageRecord({
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
      status: 'complete',
      confirmed: { 'input.text': args.inputTokens ?? 1000, 'output.text': args.outputTokens ?? 500 },
      attributes: { service_tier: 'default' },
      source: 'response',
    });
    await reservation.settle(usage, { httpStatus: 200, providerRequestId: `ts_req_${i}` });
    ids.push(reservation.reservationId);
  }
  const flushed = await client.flush(15000);
  await client.close(5000);
  emit({ ids, flushed, errorCount });
  process.exit(0);
} else if (mode === 'admit_raw') {
  const client = new AdmissionClient({
    serverUrl: args.serverUrl,
    apiKey: args.apiKey,
    timeoutMs: 5000,
    requestTimeoutMs: 5000,
    transport: fetch,
  });
  const request = new AdmissionRequest({
    reservationId: args.reservationId,
    logicalCallId: args.logicalCallId,
    tags: args.tags ?? {},
    boundNano: BigInt(args.boundNano),
    boundQuality: 'provisional',
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
    leaseSeconds: 600,
    customer: args.customer ?? null,
  });
  const result = await client.admit(request);
  emit({
    reservationId: result.reservationId,
    decision: result.decision,
    holdNano: result.holdNano.toString(),
    replay: result.replay,
  });
  process.exit(0);
} else if (mode === 'crash_settle') {
  const client = await makeClient({ ship: false });
  const bound = Bound.manual({
    nano: BigInt(args.nano ?? '1000000000'),
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
  });
  const reservation = client.reserve(bound, {
    tags: { ...(args.tags ?? {}), worker: 'ts-crash' },
    ...(args.customer ? { customer: args.customer } : {}),
  });
  await reservation.open();
  await reservation.run(async () => 'ok');
  await reservation.settle(
    new UsageRecord({
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
      status: 'complete',
      confirmed: { 'input.text': 400, 'output.text': 200 },
      attributes: { service_tier: 'default' },
      source: 'response',
    }),
  );
  emit({
    instanceId: client.runtime.instanceId,
    reservationId: reservation.reservationId,
    crashed: true,
  });
  // Simulate an abrupt crash without close/flush.
  process.exit(0);
} else if (mode === 'recover') {
  const client = await makeClient();
  await client.start();
  const flushed = await client.flush(15000);
  await client.close(5000);
  emit({ recovered: true, flushed });
  process.exit(0);
} else if (mode === 'customers') {
  const client = await makeClient();
  const { withCustomer } = await import(dist);
  const count = Number(args.count ?? 5);
  const nano = BigInt(args.nano ?? '1000000000');
  const bound = Bound.manual({ nano, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' });
  const rl = createInterface({ input: process.stdin });
  const lines = rl[Symbol.asyncIterator]();
  const waitLine = async () => {
    const next = await lines.next();
    return next.done ? null : String(next.value).trim();
  };
  emit({ awaitingStart: true });
  await waitLine();
  const reservations = [];
  const results = await Promise.all(
    Array.from({ length: count }, async (_, index) =>
      withCustomer(`ts-cust-${index}`, async () => {
        const reservation = client.reserve(bound, {
          tags: { ...(args.tags ?? {}), request: `ts-request-${index}` },
        });
        await reservation.open();
        reservations.push(reservation);
        return reservation.reservationId;
      }),
    ),
  );
  emit({ ready: true, ids: results });
  await waitLine();
  for (const reservation of reservations) await reservation.release().catch(() => undefined);
  const flushed = await client.flush(15000);
  await client.close(5000);
  emit({ released: true, flushed });
  process.exit(0);
} else if (mode === 'stream_cut') {
  const client = await makeClient();
  const provider = new Anthropic({ apiKey: 'unused', baseURL: args.providerUrl, maxRetries: 0 });
  const bound = Bound.manual({
    nano: 1_000_000n,
    provider: 'anthropic',
    api: 'messages',
    model: 'claude-3-5-haiku-latest',
  });
  let caught = null;
  let stream = null;
  try {
    stream = await anthropic(client).messagesStream(
      provider,
      {
        model: 'claude-3-5-haiku-latest',
        max_tokens: 100,
        messages: [{ role: 'user', content: 'hello' }],
      },
      { bound, tags: { ...(args.tags ?? {}), worker: 'ts-stream' } },
    );
    try {
      for await (const event of stream) {
        void event;
      }
    } finally {
      await stream.close().catch(() => undefined);
    }
  } catch (error) {
    caught = error instanceof Error ? `${error.name}: ${error.message}` : String(error);
  }
  const flushed = await client.flush(15000);
  await client.close(5000);
  emit({ usage: stream?.usage?.usage ?? null, end: stream?.usage?.stream ?? null, caught, flushed });
  process.exit(0);
} else if (mode === 'leases') {
  // One process under a failure policy, driven step by step: one command per line.
  const client = await makeClient();
  const bound = Bound.manual({
    nano: BigInt(args.nano),
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
  });
  const usage = new UsageRecord({
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
    status: 'complete',
    confirmed: { 'input.text': args.inputTokens, 'output.text': args.outputTokens },
    attributes: { service_tier: 'default' },
    source: 'response',
  });
  const call = async () => {
    try {
      const reservation = await client.reserve(bound, { tags: args.tags ?? {} }).open();
      await reservation.run(async () => 'ok');
      const { enforcement } = reservation;
      await reservation.settle(usage, { httpStatus: 200 });
      return enforcement;
    } catch (error) {
      if (error instanceof EnforcementUnavailable) return `refused:${error.policy}`;
      if (error instanceof BudgetExceeded) return 'denied';
      throw error;
    }
  };
  const until = async (condition) => {
    while (!condition()) await new Promise((resolve) => setTimeout(resolve, 5));
  };
  const commands = {
    call: async (count) => {
      const outcomes = {};
      for (const outcome of await Promise.all(Array.from({ length: Number(count) }, call))) {
        outcomes[outcome] = (outcomes[outcome] ?? 0) + 1;
      }
      return outcomes;
    },
    lease: () => until(() => client.enforcementStatus().leases === 1),
    policy: (name) => until(() => client.runtime.leases.policy(args.tags ?? {}) === name),
    recovered: () => until(() => !client.enforcementStatus().failOpenActive),
    flush: () => client.flush(30_000),
    close: () => client.close(30_000),
    crash: async () => {
      const reservation = await client.reserve(bound, { tags: args.tags ?? {} }).open();
      await reservation.run(async () => process.kill(process.pid, 'SIGKILL'));
    },
  };
  emit({ ready: true });
  for await (const line of createInterface({ input: process.stdin })) {
    const [name, ...rest] = line.trim().split(' ');
    const result = await commands[name](...rest);
    emit({ [name]: result ?? null });
    if (name === 'close') process.exit(0);
  }
} else if (mode === 'facts') {
  // Canonical encodings of the client lease facts, for a comparison with the Python ones.
  const common = {
    instanceId: '0123456789abcdef0123456789abcdef',
    localSeq: 7,
    sequence: 1,
    reservationId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a80',
    occurredAt: new Date('2026-12-22T01:02:03.004Z'),
  };
  const call = {
    logicalCallId: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a81',
    boundNano: 2n ** 53n + 1n,
    boundQuality: 'verified',
    provider: 'openai',
    api: 'chat.completions',
    model: 'gpt-4o-mini',
    leaseSeconds: 600,
  };
  // These two keys sort differently by UTF-16 code unit and by code point.
  const tags = { '\u{ffee}': 'a', '\u{1f600}': 'b', team: 'caf\u00e9 "x"\n\u2028' };
  const id = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a82';
  emit(
    [
      { kind: 'lease_debit', call, tags, leaseId: id, leaseSeq: 3 },
      { kind: 'unenforced_call', call, tags: {}, activationId: id },
      { kind: 'lease_returned', leaseSeq: 0, returnKey: 'ab'.repeat(32) },
    ].map((fields) =>
      Buffer.from(new Fact({ ...common, ...fields }).canonicalJson()).toString('base64'),
    ),
  );
} else {
  throw new Error(`unknown mode ${String(mode)}`);
}
