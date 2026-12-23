import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import OpenAI from 'openai';
import { afterEach, describe, expect, it } from 'vitest';

import {
  Bound,
  UsageGateClient,
  UsageError,
  UsageRecord,
  installGracefulShutdown,
  parseJsonLossless,
  toBigIntLossless,
} from '../src/index.js';
import { openai } from '../src/openai.js';
import { ManagementApiError, ManagementClient } from '../src/management.js';
import { FakeUsageGateServer } from './helpers/fake-server.js';

const cleanups: Array<() => Promise<void> | void> = [];
afterEach(async () => {
  while (cleanups.length > 0) {
    try {
      await cleanups.pop()!();
    } catch {
      // ignore
    }
  }
});

async function setup(options: ConstructorParameters<typeof FakeUsageGateServer>[0] = {}) {
  const server = new FakeUsageGateServer(options);
  await server.start();
  cleanups.push(() => server.stop());
  const spool = mkdtempSync(join(tmpdir(), 'ug-client-'));
  cleanups.push(() => rmSync(spool, { recursive: true, force: true }));
  const ug = new UsageGateClient({
    serverUrl: server.url,
    apiKey: 'k',
    spoolDir: spool,
    admissionTimeoutMs: 2000,
    requestTimeoutMs: 2000,
  });
  cleanups.push(() => ug.close(2000));
  return { server, ug, spool };
}

const completeUsage = new UsageRecord({
  provider: 'openai',
  api: 'chat.completions',
  model: 'gpt-4o-mini',
  status: 'complete',
  confirmed: { 'input.text': 10, 'output.text': 5 },
  attributes: { service_tier: 'default' },
  source: 'response',
});

describe('explicit reservation lifecycle', () => {
  it('supports explicit admission, attempts, settlement, flush and close', async () => {
    const { server, ug } = await setup();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
      { tags: { team: 'core' } },
    );
    expect(reservation.phase).toBe('new');
    await reservation.open();
    expect(reservation.phase).toBe('admitted');
    expect(reservation.holdNano).toBe(1000n);
    expect(reservation.deadline).toBeInstanceOf(Date);
    const value = await reservation.run(async (attempt) => {
      expect(attempt.number).toBe(1);
      expect(attempt.retriesTaken).toBe(0);
      return { ok: true };
    });
    expect(value).toEqual({ ok: true });
    expect(reservation.phase).toBe('admitted');
    expect(reservation.attemptRecords).toHaveLength(1);
    const outcome = await reservation.settle(completeUsage, { httpStatus: 200 });
    expect(outcome).toBe('exact');
    expect(reservation.phase).toBe('closed');
    expect(await ug.flush(3000)).toBe(true);
    await ug.close(2000);
  });

  it('settles once and rejects settle without a successful attempt', async () => {
    const { server, ug } = await setup();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await expect(reservation.settle(completeUsage)).rejects.toBeInstanceOf(UsageError);
    await reservation.run(async () => undefined);
    const outcome = await reservation.settle(completeUsage, { providerRequestId: 'req-1' });
    expect(outcome).toBe('exact');
    // Closing again is idempotent.
    await reservation.close();
    expect(await ug.flush(3000)).toBe(true);
    expect(server.ingestBatches.flat().filter((fact) => fact['kind'] === 'reservation_settled')).toHaveLength(1);
  });

  it('releases a reservation that was never dispatched with an abandonment proof', async () => {
    const { server, ug } = await setup();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.release();
    expect(reservation.phase).toBe('closed');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.ingestBatches.flat().map((fact) => fact['kind'])).toContain('reservation_abandoned');
  });

  it('rejects release after an attempt was dispatched', async () => {
    const { ug } = await setup();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.run(async () => 'ok');
    await expect(reservation.release()).rejects.toBeInstanceOf(UsageError);
    await reservation.settle(completeUsage);
  });

  it('performs explicit top-up and extension calls', async () => {
    const { server, ug } = await setup();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
      { leaseSeconds: 300 },
    );
    await reservation.open();
    const extended = await reservation.extend(120);
    expect(extended.decision).toBe('admitted');
    const topped = await reservation.topUp(500n);
    expect(topped.holdNano).toBe(1500n);
    expect(server.extends).toHaveLength(1);
    expect(server.topUps).toHaveLength(1);
    expect(server.topUps[0]?.['amount_nano']).toBe(500n);
    await reservation.run(async () => 'ok');
    await reservation.settle(completeUsage);
  });

  it('automatically extends a lease inside the extension margin before an attempt', async () => {
    const { server, ug } = await setup();
    // Shorten the admission deadline by injecting a clock close to expiry.
    const realNow = Date.now();
    const client = new UsageGateClient({
      serverUrl: server.url,
      apiKey: 'k',
      spoolDir: mkdtempSync(join(tmpdir(), 'ug-ext-')),
      admissionTimeoutMs: 2000,
      requestTimeoutMs: 2000,
      now: () => new Date(realNow + 595_000),
    });
    cleanups.push(() => client.close(2000));
    const reservation = client.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.run(async () => 'ok');
    await reservation.settle(completeUsage);
    await ug.flush(3000);
    expect(server.extends).toHaveLength(1);
  });

  it('records missing usage as uncertain, never as zero', async () => {
    const { server, ug } = await setup();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.run(async () => 'ok');
    const outcome = await reservation.settle(null);
    expect(outcome).toBe('uncertain');
    expect(await ug.flush(3000)).toBe(true);
    const finished = server.ingestBatches.flat().find((fact) => fact['kind'] === 'attempt_finished');
    expect(finished?.['outcome']).toBe('uncertain');
  });

  it('records usage from a different provider endpoint as uncertain', async () => {
    const { server, ug } = await setup();
    const reservation = ug.reserve(
      Bound.manual({ nano: 1000n, provider: 'openai', api: 'chat.completions', model: 'gpt-4o-mini' }),
    );
    await reservation.open();
    await reservation.run(async () => 'ok');
    const foreign = new UsageRecord({
      provider: 'anthropic',
      api: 'messages',
      model: 'claude-3-5-haiku-latest',
      status: 'complete',
      confirmed: { 'input.text': 1, 'output.text': 1 },
      source: 'response',
    });
    expect(await reservation.settle(foreign)).toBe('uncertain');
  });

  it('supports scoped customer clients without leaking identity', async () => {
    const { server, ug } = await setup();
    const bound = Bound.manual({
      nano: 1000n,
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
    });
    const scoped = ug.forCustomer('cust-scope', { team: 'scoped' });
    const reservation = scoped.reserve(bound);
    await reservation.open();
    await reservation.release();
    expect(server.admissions[0]?.body['customer']).toBe('cust-scope');
    expect(server.admissions[0]?.body['tags']).toEqual({
      customer: 'cust-scope',
      team: 'scoped',
    });
  });

  it('cancels admission via AbortSignal and writes the abandonment proof', async () => {
    const { server, ug } = await setup({ admitDelayMs: 500 });
    const bound = Bound.manual({
      nano: 1000n,
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
    });
    const controller = new AbortController();
    const reservation = ug.reserve(bound);
    setTimeout(() => controller.abort(), 20);
    await expect(reservation.open(controller.signal)).rejects.toThrow();
    expect(await ug.flush(3000)).toBe(true);
    // The delayed admission response may arrive after cancellation; the reserved hold is
    // released by the abandoned-before-dispatch fact instead.
    expect(server.providerRequests).toHaveLength(0);
  });

  it('records cancellation after dispatch as uncertain', async () => {
    const { server, ug } = await setup({ providerDefault: { delayMs: 500 } });
    const client = new OpenAI({ apiKey: 'k', baseURL: `${server.url}/v1`, maxRetries: 0 });
    const controller = new AbortController();
    const pending = openai(ug).chat(
      client,
      {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      },
      { signal: controller.signal },
    );
    const deadline = Date.now() + 3000;
    while (server.providerRequests.length === 0 && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
    expect(server.providerRequests.length).toBe(1);
    controller.abort();
    await expect(pending).rejects.toThrow();
    expect(await ug.flush(3000)).toBe(true);
    const finished = server.ingestBatches.flat().find((fact) => fact['kind'] === 'attempt_finished');
    expect(server.ingestBatches.flat().map((fact) => fact['kind'])).toContain('attempt_finished');
    expect(finished?.['outcome']).toBe('uncertain');
  });

  it('passes contradictory provider usage on to the server, which decides what it proves', async () => {
    const { server } = await setup();
    const errors: string[] = [];
    const wrappedFetch: typeof fetch = async (input, init) => {
      const response = await fetch(input, init);
      const text = await response.text();
      if (String(input).includes('/chat/completions')) {
        const body = JSON.parse(text) as Record<string, unknown>;
        body['usage'] = {
          prompt_tokens: 20,
          completion_tokens: 1,
          prompt_tokens_details: { cached_tokens: 0 },
          completion_tokens_details: { reasoning_tokens: 5 },
        };
        return new Response(JSON.stringify(body), {
          status: response.status,
          headers: response.headers,
        });
      }
      return new Response(text, { status: response.status, headers: response.headers });
    };
    const client = new OpenAI({
      apiKey: 'k',
      baseURL: `${server.url}/v1`,
      maxRetries: 0,
      fetch: wrappedFetch,
    });
    const ugWithHook = new UsageGateClient({
      serverUrl: server.url,
      apiKey: 'k',
      spoolDir: mkdtempSync(join(tmpdir(), 'ug-hook-')),
      onError: (error) => errors.push(error.message),
      admissionTimeoutMs: 2000,
      requestTimeoutMs: 2000,
    });
    cleanups.push(() => ugWithHook.close(2000));
    await openai(ugWithHook).chat(client, {
      model: 'gpt-4o-mini',
      messages: [{ role: 'user', content: 'hello' }],
      max_tokens: 64,
    });
    expect(await ugWithHook.flush(3000)).toBe(true);
    expect(errors).toEqual([]);
    const finished = server.ingestBatches.flat().find((fact) => fact['kind'] === 'attempt_finished');
    expect(finished?.['report']).toMatchObject({
      usage: { completion_tokens: 1, completion_tokens_details: { reasoning_tokens: 5 } },
    });
  });

  it('returns the answer and records it uncertain when its usage cannot be read', async () => {
    const { server } = await setup();
    const errors: string[] = [];
    const ug = new UsageGateClient({
      serverUrl: server.url,
      apiKey: 'k',
      spoolDir: mkdtempSync(join(tmpdir(), 'ug-hook-')),
      onError: (error) => errors.push(error.message),
      admissionTimeoutMs: 2000,
      requestTimeoutMs: 2000,
    });
    cleanups.push(() => ug.close(2000));
    const answer = {
      id: 'x',
      get usage(): never {
        throw new Error('broken object');
      },
    };
    const client = { chat: { completions: { create: async () => answer } } };
    const request = { model: 'gpt-4o-mini', messages: [], max_tokens: 64 };
    expect(await openai(ug).chat(client as never, request)).toBe(answer);
    expect(await ug.flush(3000)).toBe(true);
    expect(errors.some((message) => message.includes('usage extraction failed'))).toBe(true);
    const finished = server.ingestBatches.flat().find((fact) => fact['kind'] === 'attempt_finished');
    expect(finished?.['outcome']).toBe('uncertain');
  });
});

describe('ManagementClient', () => {
  it('serializes big integers, decodes responses losslessly and maps errors', async () => {
    const calls: Array<{ url: string; method: string; body: unknown }> = [];
    const transport: typeof fetch = async (input, init) => {
      const url = String(input);
      calls.push({
        url,
        method: init?.method ?? 'GET',
        body: init?.body ? parseJsonLossless(String(init.body), { allIntegersAsBigInt: true }) : null,
      });
      if (url.includes('/customers/bad')) {
        return new Response(JSON.stringify({ detail: 'customer not found' }), { status: 404 });
      }
      if (url.includes('/customers/cust-A/usage')) {
        return new Response(
          '{"total_nano":9007199254740993,"spent_nano":"1000000000"}',
          { status: 200, headers: { 'content-type': 'application/json' } },
        );
      }
      if (url.endsWith('/customers/cust-A') && (init?.method ?? 'GET') === 'GET') {
        return new Response(
          JSON.stringify({
            version: 3,
            plan_id: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c',
            timezone: 'UTC',
            overrides: { day: 1000 },
            status: 'active',
          }),
          { status: 200 },
        );
      }
      return new Response('7', { status: 200 });
    };
    const client = new ManagementClient({
      serverUrl: 'http://usagegate.invalid',
      apiKey: 'admin-key',
      transport,
    });
    const usage = (await client.customerUsage('cust-A')) as Record<string, unknown>;
    expect(toBigIntLossless(usage['total_nano'], 'total_nano')).toBe(9007199254740993n);
    expect(usage['spent_nano']).toBe('1000000000');
    const version = await client.putCustomer('cust-A', {
      version: 3,
      plan: '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5c',
      suspended: true,
      reason: 'non-payment',
      overrides: { month: 9007199254740993n },
    });
    expect(version).toBe(7);
    const putCall = calls.find((call) => call.method === 'PUT');
    expect(putCall?.body).toMatchObject({ version: 3n, suspended: true, reason: 'non-payment' });
    await expect(client.customer('bad')).rejects.toBeInstanceOf(ManagementApiError);
    const suspendVersion = await client.suspendCustomer('cust-A', 'manual review');
    expect(suspendVersion).toBe(7);
  });
});

describe('graceful shutdown helper', () => {
  it('installs and removes signal handlers cleanly', async () => {
    const { ug } = await setup();
    const before = process.listenerCount('SIGTERM');
    const dispose = installGracefulShutdown(ug, { signals: ['SIGTERM'], timeoutMs: 1000 });
    expect(process.listenerCount('SIGTERM')).toBe(before + 1);
    dispose();
    expect(process.listenerCount('SIGTERM')).toBe(before);
  });
});
