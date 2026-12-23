import { mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  ConfigurationError,
  EnforcementUnavailable,
  IncompatibleServer,
  UsageGateClient,
  UnboundedAdmission,
  UnboundedRequest,
  UsageError,
  usageReporter,
  type UsageGateClientOptions,
} from '../src/index.js';
import { openai } from '../src/openai.js';
import { inspectException } from '../src/outcomes.js';
import { usagegateMiddleware, type VercelCallOptionsLike } from '../src/vercel.js';
import { FakeUsageGateServer, type FakeUsageGateOptions } from './helpers/fake-server.js';

type Json = Record<string, any>;

const API = 'chat.completions';
const SECRET = 'PRIVATE-customer-text';

const cleanups: Array<() => Promise<unknown> | unknown> = [];
afterEach(async () => {
  while (cleanups.length > 0) await cleanups.pop()!();
});

async function setup(
  server: FakeUsageGateOptions = {},
  options: Partial<UsageGateClientOptions> = {},
): Promise<{ server: FakeUsageGateServer; ug: UsageGateClient; spool: string }> {
  const fake = new FakeUsageGateServer(server);
  await fake.start();
  cleanups.push(() => fake.stop());
  const spool = mkdtempSync(join(tmpdir(), 'ug-measured-'));
  cleanups.push(() => rmSync(spool, { recursive: true, force: true }));
  const ug = new UsageGateClient({
    serverUrl: fake.url,
    apiKey: 'k',
    spoolDir: spool,
    tags: { team: 'a' },
    admissionTimeoutMs: 2000,
    requestTimeoutMs: 2000,
    ...options,
  });
  cleanups.push(() => ug.close(2000));
  return { server: fake, ug, spool };
}

const request = (content = 'hi', model = 'gpt-4o-mini'): Json => ({
  model,
  max_tokens: 10,
  messages: [{ role: 'user', content }],
});

async function call(ug: UsageGateClient, params = request()) {
  const reservation = await ug.reserve(ug.quote('openai', API, params)).open();
  await reservation.run(async () => 'ok');
  const usage = { prompt_tokens: 3, completion_tokens: 2 };
  await reservation.settle(usageReporter('openai', API).respond({ model: params['model'], usage }));
  return reservation;
}

const factsOf = (server: FakeUsageGateServer): Json[] => server.ingestBatches.flat() as Json[];

describe('measured admission', () => {
  it('takes the bound from the admission itself, in one round trip', async () => {
    const { server, ug } = await setup();
    const bound = ug.quote('openai', API, request());
    expect(bound.priced).toBe(false);
    expect(() => bound.holdNano).toThrow(UsageError);
    const reservation = await ug.reserve(bound).open();
    // The rates of helpers/fake-pricing.ts.
    const [measured] = server.admissions[0]!.body['measurements'] as Json[];
    const tokens = measured!['text_bytes'] + 16n + 8n;
    expect(reservation.holdNano).toBe(tokens * 150n + 10n * 600n);
    expect(reservation.attemptNano).toBe(reservation.holdNano);
    expect(reservation.quality).toBe('provisional');
    expect(server.admissions).toHaveLength(1);
    await reservation.close();
  });

  it('shows the same amount beforehand without reserving it', async () => {
    const { server, ug } = await setup();
    const quoted = await ug.fetchQuote('openai', API, request());
    expect(quoted.priced).toBe(true);
    expect(server.holds.size).toBe(0);
    const reservation = await ug.reserve(quoted).open();
    expect(reservation.holdNano).toBe(quoted.holdNano);
    await reservation.close();
    await expect(ug.fetchQuote('openai', API, request('hi', 'unknown'))).rejects.toBeInstanceOf(UnboundedRequest);
    server.down = true;
    await expect(ug.fetchQuote('openai', API, request())).rejects.toBeInstanceOf(EnforcementUnavailable);
    server.down = false;
  });

  it('reserves and dispatches nothing when the server finds no bound', async () => {
    const { server, ug } = await setup();
    const caught = await ug
      .reserve(ug.quote('openai', API, request('hi', 'unknown')))
      .open()
      .catch((error: unknown) => error);
    expect(caught).toBeInstanceOf(UnboundedAdmission);
    expect(caught).toMatchObject({ status: 422, errorCode: 'unbounded_request', reasons: ['the model has no price'] });
    expect(server.holds.size).toBe(0);
    expect(await ug.flush(3000)).toBe(true);
    expect(factsOf(server).map((fact) => fact['kind'])).toEqual(['reservation_abandoned']);
  });

  it('refuses a malformed request before any network I/O', async () => {
    const { server, ug } = await setup();
    expect(() => ug.quote('openai', API, { messages: [] })).toThrow(UnboundedRequest);
    expect(server.admissions).toHaveLength(0);
  });

  it('refuses the options of local pricing with a way out', async () => {
    for (const option of [{ catalog: {} }, { profiles: {} }]) {
      const make = () => new UsageGateClient({ serverUrl: 'http://x', apiKey: 'k', spoolDir: '/tmp', ...option });
      expect(make).toThrow(ConfigurationError);
      expect(make).toThrow(/server computes/);
    }
  });
});

describe('content', () => {
  it('never leaves the process and is never written to disk', async () => {
    const { server, ug, spool } = await setup({}, { clientLeases: true, onError: () => {} });
    const reply = {
      id: 'x',
      model: 'gpt-4o-mini',
      choices: [{ message: { content: SECRET }, finish_reason: 'stop' }],
      usage: { prompt_tokens: 3, completion_tokens: 2, note: SECRET, [SECRET]: 4 },
    };
    const client = { chat: { completions: { create: async () => reply } } } as never;
    const params = {
      ...request(SECRET),
      tools: [{ type: 'function', function: { name: SECRET, parameters: { description: SECRET } } }],
      metadata: { note: SECRET },
    };
    const calls = openai(ug);
    await calls.chat(client, params);
    await vi.waitFor(() => expect(ug.enforcementStatus().leases).toBe(1));
    await calls.chat(client, params);
    expect(server.admissions).toHaveLength(1); // the second call was admitted by the lease
    const failing = { chat: { completions: { create: async () => Promise.reject(new Error(SECRET)) } } } as never;
    await expect(calls.chat(failing, params, { maxRetries: 0 })).rejects.toThrow(SECRET);
    expect(await ug.flush(3000)).toBe(true);
    const sent = JSON.stringify(
      [server.admissions.map((entry) => entry.body), server.control.calls, server.ingestBatches],
      (_key, value: unknown) => (typeof value === 'bigint' ? String(value) : value),
    );
    expect(sent).not.toContain('PRIVATE');
    for (const name of readdirSync(spool, { recursive: true, withFileTypes: true })) {
      if (!name.isFile()) continue;
      expect(readFileSync(join(name.parentPath, name.name)).includes('PRIVATE'), name.name).toBe(false);
    }
  });
});

describe('servers of other releases', () => {
  it('are refused with an actionable error before the provider is called', async () => {
    const { server, ug } = await setup({ contracts: null });
    const dispatched = vi.fn(async () => 'ok');
    const reservation = ug.reserve(ug.quote('openai', API, request()));
    await expect(reservation.run(dispatched)).rejects.toMatchObject({
      name: 'IncompatibleServer',
      contract: 'measurement',
    });
    expect(dispatched).not.toHaveBeenCalled();
    expect(server.holds.size).toBe(0);
  });

  it('get their reservation back when they took an amount but cannot read reports', async () => {
    const { server, ug } = await setup({ contracts: 'measurement=1' });
    const opened = ug.reserve(ug.quote('openai', API, request())).open();
    await expect(opened).rejects.toBeInstanceOf(IncompatibleServer);
    await expect(opened).rejects.toMatchObject({ contract: 'report' });
    expect(await ug.flush(3000)).toBe(true);
    expect(factsOf(server).map((fact) => fact['kind'])).toEqual(['reservation_abandoned']);
  });

  it('may read newer versions than this SDK writes', async () => {
    const { ug } = await setup({ contracts: 'measurement=3, report=2, other=1' });
    expect((await call(ug)).enforcement).toBe('admission');
  });
});

describe('admission from a client lease', () => {
  const LEASED = { clientLeases: true } as const;
  const lease = (ug: UsageGateClient) => vi.waitFor(() => expect(ug.enforcementStatus().leases).toBe(1));

  it('needs rates of the same class of requests, and else asks the server', async () => {
    const { server, ug } = await setup({ control: { amount: 1_000_000_000n } }, LEASED);
    await call(ug);
    await lease(ug);
    expect((await call(ug, request('a longer text than before'))).enforcement).toBe('client_lease');
    expect(server.admissions).toHaveLength(1);
    // Another model, tier or cap rule may have other prices.
    expect((await call(ug, request('hi', 'gpt-4o'))).enforcement).toBe('admission');
    expect((await call(ug, { ...request(), service_tier: 'flex' })).enforcement).toBe('admission');
    expect(server.admissions).toHaveLength(3);
    expect((await call(ug, request('hi', 'gpt-4o'))).enforcement).toBe('client_lease');
    expect(server.admissions).toHaveLength(3);
  });

  it('holds exactly what the server would hold', async () => {
    const { server, ug } = await setup({ control: { amount: 1_000_000_000n } }, LEASED);
    await call(ug);
    await lease(ug);
    const params = request('é'.repeat(40));
    const offline = await call(ug, params);
    expect(offline.enforcement).toBe('client_lease');
    expect(offline.holdNano).toBe((await ug.fetchQuote('openai', API, params)).holdNano);
    expect(await ug.flush(3000)).toBe(true);
    const debit = factsOf(server).find((fact) => fact['kind'] === 'lease_debit')!;
    expect(BigInt(debit['call'].bound_nano)).toBe(offline.holdNano);
  });

  it('asks again when the rates are too old', async () => {
    const { server, ug } = await setup({ control: { amount: 1_000_000_000n } }, LEASED);
    await call(ug);
    await lease(ug);
    const leases = ug.runtime.leases!;
    const [measurement] = ug.quote('openai', API, request()).measured!.measurements;
    expect(leases.bound(measurement!)).not.toBeNull();
    const later = leases.now() + 600_001; // their lifetime is 600 s
    Object.assign(leases, { clock: () => later });
    expect(leases.bound(measurement!)).toBeNull();
    expect((await call(ug)).enforcement).toBe('admission');
    expect(server.admissions).toHaveLength(2);
  });
});

describe('fail_open', () => {
  it('states the exposure from known rates and invents none', async () => {
    const { server, ug } = await setup(
      { control: { policy: 'fail_open' } },
      { failOpen: true, admissionTimeoutMs: 100, onError: () => {} },
    );
    const online = await call(ug);
    await vi.waitFor(() => expect(server.control.count('failure-policy')).toBeGreaterThan(0));
    server.down = true;
    const open = await call(ug);
    expect(open.enforcement).toBe('unenforced');
    expect(open.attemptNano).toBe(online.attemptNano);
    expect(ug.enforcementStatus()).toMatchObject({ failOpenActive: true });
    // This process never had a request to this model admitted: there is no amount to record.
    const dispatched = vi.fn(async () => 'ok');
    const unknown = ug.reserve(ug.quote('openai', API, request('hi', 'gpt-4o')));
    await expect(unknown.run(dispatched)).rejects.toBeInstanceOf(EnforcementUnavailable);
    expect(dispatched).not.toHaveBeenCalled();
    server.down = false;
  });
});

describe('what the AI SDK middleware measures', () => {
  async function measured(provider: string, modelId: string, params: VercelCallOptionsLike): Promise<Json> {
    const { server, ug } = await setup();
    const usage = { inputTokens: { total: 1, noCache: 1 }, outputTokens: { total: 1, text: 1 } };
    const doGenerate = async () => ({ content: [], finishReason: { unified: 'stop' }, usage });
    const model = { provider, modelId };
    await usagegateMiddleware(ug).wrapGenerate({ doGenerate, doStream: doGenerate, params, model });
    const body = server.admissions[0]!.body;
    expect(JSON.stringify(body, (_k, v: unknown) => (typeof v === 'bigint' ? Number(v) : v))).not.toContain('PRIVATE');
    return JSON.parse(
      JSON.stringify((body['measurements'] as Json[])[0], (_k, v: unknown) => (typeof v === 'bigint' ? Number(v) : v)),
    ) as Json;
  }

  const prompt = [
    { role: 'system', content: SECRET },
    { role: 'user', content: [{ type: 'text', text: SECRET }] },
  ];
  const lookup = { type: 'function', name: 'lookup', inputSchema: { type: 'object' } };

  it.each([
    ['openai.chat', 'gpt-4o-mini'],
    ['openai.responses', 'gpt-4o-mini'],
    ['anthropic.messages', 'claude-haiku-4-5'],
    ['google.generative-ai', 'gemini-2.5-flash'],
  ])('covers text, tools and the output cap (%s)', async (provider, model) => {
    const found = await measured(provider, model, { prompt, tools: [lookup], maxOutputTokens: 64 });
    expect(found['text_bytes']).toBeGreaterThanOrEqual(2 * SECRET.length);
    expect(found).toMatchObject({ tools: 1, output_cap: 64, unsupported: [] });
  });

  it.each([
    ['openai.chat', 'openai.web_search_preview'],
    ['openai.responses', 'openai.web_search'],
    ['anthropic.messages', 'anthropic.web_search_20250305'],
    ['google.generative-ai', 'google.google_search'],
  ])('does not take a provider tool for a function (%s)', async (provider, id) => {
    const tools = [{ type: 'provider', id, name: 'search', args: {} }];
    const found = await measured(provider, 'm', { prompt, tools, maxOutputTokens: 64 });
    expect(found['unsupported']).toContain('server_tools');
  });

  it.each(['openai.chat', 'openai.responses', 'anthropic.messages', 'google.generative-ai'])(
    'does not bound files by their size (%s)',
    async (provider) => {
      const file = { type: 'file', mediaType: 'image/png', data: new Uint8Array(64) };
      const result = { type: 'tool-result', output: { type: 'content', value: [{ type: 'file-data', data: 'x' }] } };
      for (const part of [file, result]) {
        const content = [{ role: part === file ? 'user' : 'tool', content: [part] }];
        const found = await measured(provider, 'm', { prompt: content, maxOutputTokens: 64 });
        expect(found['unsupported']).toContain('multimodal_input');
      }
    },
  );

  it('adds the thinking budget that the Anthropic package adds to the cap', async () => {
    const anthropic = (options: Json, rest: Json = {}) =>
      measured('anthropic.messages', 'claude-haiku-4-5', {
        prompt,
        maxOutputTokens: 100,
        providerOptions: { anthropic: options },
        ...rest,
      });
    expect((await anthropic({ thinking: { type: 'enabled', budgetTokens: 2000 } }))['output_cap']).toBe(2100);
    expect((await anthropic({ thinking: { type: 'enabled' } }))['output_cap']).toBe(1124);
    expect((await anthropic({ thinking: { type: 'disabled' } }))['output_cap']).toBe(100);
    expect((await anthropic({}, { reasoning: 'high' }))['output_cap']).toBeNull();
  });

  it('reads price-relevant provider options and cache settings', async () => {
    const tier = await measured('openai.chat', 'm', {
      prompt,
      maxOutputTokens: 5,
      providerOptions: { openai: { serviceTier: 'flex', maxCompletionTokens: 50, user: SECRET } },
    });
    expect(tier).toMatchObject({ requested: { service_tier: 'flex' }, output_cap: 50 });
    const cached = await measured('anthropic.messages', 'c', {
      prompt: [
        {
          role: 'user',
          content: [{ type: 'text', text: SECRET }],
          providerOptions: { anthropic: { cacheControl: { type: 'ephemeral', ttl: '1h' } } },
        },
      ],
      maxOutputTokens: 5,
      providerOptions: { anthropic: { fallbacks: [{ model: 'other' }] } },
    });
    expect(cached['cache_writes']).toContain('1h');
    expect(cached['unsupported']).toContain('server_context');
    const schema = { type: 'object', description: 'x'.repeat(500) };
    for (const provider of ['openai.chat', 'openai.responses', 'anthropic.messages', 'google.generative-ai']) {
      const formatted = await measured(provider, 'm', {
        prompt,
        maxOutputTokens: 5,
        responseFormat: { type: 'json', schema },
      });
      expect(formatted['text_bytes'], provider).toBeGreaterThan(500);
    }
  });
});

describe('error types', () => {
  it.each([
    [{ type: 'invalid_request_error', code: 'x' }, 'invalid_request_error'],
    [{ type: `cannot read '${SECRET}'`, code: 'bad_input' }, 'bad_input'],
    [{ type: `cannot read '${SECRET}'` }, 'Error'],
    [{ type: 'a'.repeat(65), code: 7 }, 'Error'],
  ])('are recorded only if they are identifiers: %j', (error, expected) => {
    const failure = inspectException(Object.assign(new Error('bad'), { status: 400, error }));
    expect([failure.failure.status, failure.errorType]).toEqual([400, expected]);
  });
});
