import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import Anthropic from '@anthropic-ai/sdk';
import { ApiError, GoogleGenAI } from '@google/genai';
import OpenAI from 'openai';
import { afterEach, describe, expect, it } from 'vitest';

import { anthropic } from '../src/anthropic.js';
import type { BatchItem } from '../src/batches.js';
import { providerCalls } from '../src/compatible.js';
import {
  BudgetExceeded,
  EnforcementUnavailable,
  IncompatibleServer,
  UsageGateClient,
  UnboundedRequest,
  type UsageGateClientOptions,
} from '../src/index.js';
import { google } from '../src/google.js';
import { openai } from '../src/openai.js';
import { FakeBatches } from './helpers/fake-batches.js';
import { FakeUsageGateServer } from './helpers/fake-server.js';
import { PYTHON_TICKET } from './helpers/python-ticket.js';

// ADR-0025. The real provider SDKs submit to an in-memory batch API (their own `fetch`).

type Json = Record<string, any>;
type Provider = 'openai' | 'anthropic' | 'google';

const PROVIDERS: Provider[] = ['openai', 'anthropic', 'google'];
const MODELS: Record<Provider, string> = {
  openai: 'gpt-4o-mini',
  anthropic: 'claude-haiku-4-5',
  google: 'gemini-2.5-flash',
};
const APIS: Record<Provider, string> = {
  openai: 'chat.completions',
  anthropic: 'messages',
  google: 'generate_content',
};

const cleanups: Array<() => Promise<void> | void> = [];
afterEach(async () => {
  while (cleanups.length > 0) {
    try {
      await cleanups.pop()!();
    } catch {
      // best effort cleanup
    }
  }
});

function request(provider: Provider, model: string = MODELS[provider]): Record<string, unknown> {
  if (provider === 'google') {
    return { model, contents: 'hi', config: { maxOutputTokens: 16, thinkingConfig: { thinkingBudget: 0 } } };
  }
  return { model, max_tokens: 16, messages: [{ role: 'user', content: 'hi' }] };
}

function items(provider: Provider, ...names: string[]): Array<[string, Record<string, unknown>]> {
  return names.map((name) => [name, request(provider)]);
}

function sdk(provider: Provider, fake: FakeBatches, maxRetries = 2): any {
  if (provider === 'openai') return new OpenAI({ apiKey: 'k', baseURL: 'http://openai.fake/v1', fetch: fake.fetch, maxRetries });
  if (provider === 'anthropic') return new Anthropic({ apiKey: 'k', baseURL: 'http://anthropic.fake', fetch: fake.fetch, maxRetries });
  return new GoogleGenAI({ apiKey: 'k', httpOptions: { baseUrl: 'http://gemini.fake', fetch: fake.fetch } });
}

function callsFor(ug: UsageGateClient, provider: Provider) {
  return provider === 'openai' ? openai(ug) : provider === 'anthropic' ? anthropic(ug) : google(ug);
}

/** The facts a client has written, read back from its spool (nothing is shipped). */
class Facts {
  readonly all: Json[] = [];
  constructor(private readonly ug: UsageGateClient) {}

  async read(): Promise<Json[]> {
    await this.ug.start();
    for (;;) {
      const batch = await this.ug.runtime.nextBatch();
      if (batch === null) break;
      this.all.push(...(JSON.parse(Buffer.from(batch.body).toString('utf8')) as Json[]));
      await this.ug.runtime.acknowledge(batch.instanceId, batch.end);
    }
    return this.all;
  }

  async finished(): Promise<Json[]> {
    return (await this.read()).filter((fact) => fact['kind'] === 'attempt_finished');
  }
}

async function setup(options: Partial<UsageGateClientOptions> = {}) {
  const server = new FakeUsageGateServer();
  await server.start();
  cleanups.push(() => server.stop());
  const spool = mkdtempSync(join(tmpdir(), 'ug-batches-'));
  cleanups.push(() => rmSync(spool, { recursive: true, force: true }));
  const ug = new UsageGateClient({
    serverUrl: server.url,
    apiKey: 'test-key',
    spoolDir: spool,
    ship: false,
    requestTimeoutMs: 2000,
    admissionTimeoutMs: 2000,
    ...options,
  });
  cleanups.push(() => ug.close(2000));
  return { server, ug, spool, facts: new Facts(ug) };
}

const ticketDirectory = (spool: string): string => join(spool, 'batches');

function ticketFiles(spool: string): string[] {
  try {
    return readdirSync(ticketDirectory(spool)).filter((name) => name.endsWith('.json'));
  } catch {
    return [];
  }
}

function held(server: FakeUsageGateServer): bigint {
  return [...server.holds.values()].reduce((sum, value) => sum + value, 0n);
}

/** What the server holds for one request. */
async function holdOf(ug: UsageGateClient, provider: Provider): Promise<bigint> {
  return (await ug.fetchQuote(provider, APIS[provider], request(provider))).holdNano;
}

/** The counters of the fake provider, as its API names them. */
const COUNTERS: Record<Provider, Json> = {
  openai: { prompt_tokens: 20, completion_tokens: 7 },
  anthropic: { input_tokens: 20, output_tokens: 7 },
  google: { promptTokenCount: 20, candidatesTokenCount: 7 },
};

describe('provider batches', () => {
  it.each(PROVIDERS)('reserves and settles every request with its own identity (%s)', async (provider) => {
    const { server, ug, spool, facts } = await setup();
    const fake = new FakeBatches();
    const calls = callsFor(ug, provider);
    const api = sdk(provider, fake);
    const one = await holdOf(ug, provider);
    const batch = await calls.submitBatch(api, items(provider, 'a', 'b', 'c'));
    expect(held(server)).toBe(3n * one);
    expect(await batch.refresh()).toBe('running');
    await expect(batch.results().next()).rejects.toThrow(/has not ended/);
    const intents = (await facts.read()).filter((fact) => fact['kind'] === 'attempt_intent');
    expect(new Set(intents.map((fact) => fact['intent_id'])).size).toBe(3);
    expect(intents.map((fact) => [fact['attempt_no'], fact['sequence']])).toEqual([[1, 1], [2, 2], [3, 3]]);

    const submittedAt = (JSON.parse(readFileSync(join(ticketDirectory(spool), ticketFiles(spool)[0]!), 'utf8')) as Json)['submitted_at'];
    fake.state = 'done';
    expect(await batch.wait({ pollMs: 1 })).toBe('ended');
    const results = new Map<string, BatchItem>();
    for await (const result of batch.results()) results.set(result.customId, result);
    expect([...results.keys()].sort()).toEqual(['a', 'b', 'c']);
    expect([...results.values()].every((r) => r.outcome === 'reported' && r.response !== undefined)).toBe(true);
    expect(batch.settled).toBe(true);
    expect(batch.outcomes).toEqual({ reported: 3 });

    const done = await facts.finished();
    expect(Object.fromEntries(done.map((f) => [f['attempt_no'], f['intent_id']]))).toEqual(
      Object.fromEntries(intents.map((f) => [f['attempt_no'], f['intent_id']])),
    );
    for (const fact of done) {
      expect(fact['sequence']).toBe(3 + fact['attempt_no']);
      expect(fact['report']).toMatchObject({ provider, batch: true, usage: COUNTERS[provider] });
      expect(Date.parse(fact['report'].occurred_at)).toBe(Date.parse(submittedAt));
    }
    const last = facts.all.at(-1)!;
    expect(last['kind']).toBe('reservation_settled');
    expect(last['sequence']).toBe(2 * 3 + 1);
    expect(last['attempts']).toBe(3);
    expect(await calls.batches(api)).toEqual([]);
    expect(ticketFiles(spool)).toEqual([]);
    expect(fake.creations).toBe(1);
  });

  it('is not read while the server cannot interpret reported usage', async () => {
    const { server, ug, facts } = await setup();
    const fake = new FakeBatches({ state: 'done' });
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a'));
    await batch.wait({ pollMs: 1 });
    server.contracts = null; // rolled back to an earlier release
    ug.runtime.readsReports = false;
    await expect(batch.settle()).rejects.toBeInstanceOf(IncompatibleServer);
    expect(await facts.finished()).toEqual([]);
    server.contracts = 'measurement=1, report=1';
    expect(await batch.settle()).toEqual({ reported: 1 });
  });

  it.each([false, true])(
    'keeps requests without a response charged unless the provider is trusted (trusted: %s)',
    async (trusted) => {
      for (const provider of ['openai', 'anthropic'] as const) {
        const script = { b: 'expired', c: 'cancelled', d: 'missing', e: 'error' };
        const fake = new FakeBatches({ script, state: 'done' });
        const { ug, facts } = await setup({ trustBatchResults: trusted });
        const batch = await callsFor(ug, provider).submitBatch(
          sdk(provider, fake),
          items(provider, 'a', 'b', 'c', 'd', 'e'),
        );
        await batch.wait({ pollMs: 1 });
        const outcomes: Record<string, unknown> = {};
        for await (const item of batch.results()) outcomes[item.customId] = item.outcome;
        const free = trusted ? 'not_dispatched' : 'uncertain';
        // OpenAI answers a bad request with an HTTP 400, which only the verified registry releases.
        const bad = provider === 'anthropic' ? free : 'uncertain';
        expect(outcomes, provider).toEqual({ a: 'reported', b: free, c: free, e: bad });
        const byNumber = new Map((await facts.finished()).map((f) => [f['attempt_no'], f]));
        expect(byNumber.get(4)!['outcome'], 'no result is never a proof').toBe('uncertain');
        expect(byNumber.get(4)!['error_class']).toBe('batch:missing');
        expect(byNumber.get(2)!['error_class']).toContain('expired');
      }
    },
  );

  it.each(PROVIDERS)('settles what ran when it is cancelled (%s)', async (provider) => {
    const fake = new FakeBatches({ script: { b: 'cancelled' } });
    const { ug } = await setup();
    const batch = await callsFor(ug, provider).submitBatch(sdk(provider, fake), items(provider, 'a', 'b'));
    expect(await batch.cancel()).toBe('ended');
    await batch.settle();
    // A cancelled Gemini job has no results.
    const reported = provider === 'google' ? 0 : 1;
    expect(batch.outcomes).toEqual({ ...(reported ? { reported } : {}), uncertain: 2 - reported });
  });

  it('lets another process settle from the ticket', async () => {
    const fake = new FakeBatches();
    const { ug, spool, server } = await setup();
    const first = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'user-17@example.test', 'b'), {
      tags: { team: 'x' },
    });
    const file = join(ticketDirectory(spool), ticketFiles(spool)[0]!);
    expect(statSync(file).mode & 0o077).toBe(0);
    expect(statSync(ticketDirectory(spool)).mode & 0o077).toBe(0);
    expect(readFileSync(file, 'utf8')).not.toContain('example.test');
    fake.state = 'done';
    await ug.close(2000);

    const later = new UsageGateClient({
      serverUrl: server.url,
      apiKey: 'k',
      spoolDir: spool,
      ship: false,
      requestTimeoutMs: 2000,
      admissionTimeoutMs: 2000,
    });
    cleanups.push(() => later.close(2000));
    const [batch] = await openai(later).batches(sdk('openai', fake));
    expect(batch!.id).toBe(first.id);
    expect(batch!.providerBatchId).toBe(first.providerBatchId);
    await batch!.wait({ pollMs: 1 });
    expect(await batch!.settle()).toEqual({ reported: 2 });
    await expect(openai(later).batch(sdk('openai', fake), first.id)).rejects.toThrow(/no open batch/);
    const facts = (await new Facts(later).read()).filter((fact) => fact['kind'] !== 'reservation_released');
    expect(new Set(facts.map((fact) => fact['reservation_id'])).size).toBe(1);
    const settled = facts.find((fact) => fact['kind'] === 'reservation_settled')!;
    expect(settled['tags'].team).toBe('x');
  });

  it('reads again after reading stopped early', async () => {
    const fake = new FakeBatches({ state: 'done' });
    const { ug, facts } = await setup();
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a', 'b', 'c'));
    await batch.wait({ pollMs: 1 });
    const reading = batch.results();
    expect(((await reading.next()).value as BatchItem).customId).toBe('c');
    await reading.return(undefined);
    expect(batch.settled).toBe(false);
    expect(await facts.finished()).toHaveLength(1);
    expect(await batch.settle()).toEqual({ reported: 3 });
  });

  it.each(PROVIDERS)('never repeats a creation that was not answered (%s)', async (provider) => {
    const fake = new FakeBatches({ createStatus: 500 });
    const api = sdk(provider, fake);
    const { ug, facts } = await setup();
    const calls = callsFor(ug, provider);
    const caught = await calls.submitBatch(api, items(provider, 'a', 'b')).then(
      () => undefined,
      (error: unknown) => error,
    );
    const native = { openai: OpenAI.APIError, anthropic: Anthropic.APIError, google: ApiError }[provider];
    expect(caught).toBeInstanceOf(native);
    expect((caught as Json)['usagegateNotes'][0]).toContain('may exist');
    expect(fake.creations).toBe(1);
    expect(await facts.finished()).toEqual([]);
    const [batch] = await calls.batches(api);
    fake.state = 'done';
    if (provider === 'anthropic') {
      // Its batches carry nothing that identifies them.
      await expect(batch!.refresh()).rejects.toThrow(/attach/);
      await batch!.attach([...fake.jobs.keys()][0]!);
    }
    expect(await batch!.wait({ pollMs: 1 })).toBe('ended');
    expect(await batch!.settle()).toEqual({ reported: 2 });
    expect(fake.creations).toBe(1);
  });

  it.each([false, true])('closes the reservations of a refused creation (trusted: %s)', async (trusted) => {
    const fake = new FakeBatches({ createStatus: 400 });
    const { ug, facts } = await setup({ trustBatchResults: trusted });
    await expect(openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a', 'b'))).rejects.toBeInstanceOf(
      OpenAI.BadRequestError,
    );
    expect(await openai(ug).batches(sdk('openai', fake))).toEqual([]);
    const outcome = trusted ? 'not_dispatched' : 'uncertain';
    expect((await facts.finished()).map((f) => f['outcome'])).toEqual([outcome, outcome]);
    expect(facts.all.at(-1)!['kind']).toBe('reservation_settled');
  });

  it.each(['openai', 'anthropic'] as const)('treats no connection as a proof (%s)', async (provider) => {
    const fake = new FakeBatches({ connectError: true });
    const { ug, facts } = await setup();
    await expect(callsFor(ug, provider).submitBatch(sdk(provider, fake), items(provider, 'a'))).rejects.toBeInstanceOf(
      provider === 'openai' ? OpenAI.APIConnectionError : Anthropic.APIConnectionError,
    );
    expect((await facts.finished()).map((f) => f['outcome'])).toEqual(['not_dispatched']);
  });

  it('submits nothing when one part is denied', async () => {
    const fake = new FakeBatches();
    const { server, ug, spool, facts } = await setup();
    server.limitNano = await holdOf(ug, 'openai'); // enough for one of the two models
    const both: Array<[string, Record<string, unknown>]> = [
      ['a', request('openai')],
      ['b', request('openai', 'gpt-4o')],
    ];
    await expect(openai(ug).submitBatch(sdk('openai', fake), both)).rejects.toBeInstanceOf(BudgetExceeded);
    const kinds = (await facts.read()).map((fact) => fact['kind']);
    expect(kinds).toEqual(['reservation_abandoned', 'reservation_abandoned']);
    expect(fake.files.size).toBe(0);
    expect(fake.creations).toBe(0);
    expect(ticketFiles(spool)).toEqual([]);
  });

  it('creates no batch without an admission', async () => {
    const fake = new FakeBatches();
    const { server, ug } = await setup({ admissionTimeoutMs: 300 });
    server.admissionStatuses.push(...Array<number>(50).fill(503));
    await expect(openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a'))).rejects.toBeInstanceOf(
      EnforcementUnavailable,
    );
    expect(fake.files.size).toBe(0);
  });

  it('uses several reservations for large batches', async () => {
    const fake = new FakeBatches({ state: 'done' });
    const { server, ug, facts } = await setup();
    const names = Array.from({ length: 250 }, (_, n) => `r${n}`);
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', ...names));
    expect(server.admissions).toHaveLength(3);
    await batch.wait({ pollMs: 1 });
    expect(await batch.settle()).toEqual({ reported: 250 });
    const all = await facts.read();
    const settled = all.filter((f) => f['kind'] === 'reservation_settled');
    expect(settled.map((f) => f['attempts']).sort((a, b) => a - b)).toEqual([50, 100, 100]);
    expect(new Set(all.filter((f) => f['kind'] === 'attempt_finished').map((f) => `${f['reservation_id']}/${f['attempt_no']}`)).size).toBe(250);
    expect(settled.map((f) => f['sequence']).sort((a, b) => a - b)).toEqual([101, 201, 201]);
  });

  it('extends the reservations while it is polled', async () => {
    const fake = new FakeBatches();
    const { server, ug } = await setup();
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a'));
    await batch.refresh(); // the fake grants 600 s, less than half of the lease
    expect(server.extends).toHaveLength(1);
    server.admissionStatuses.push(409);
    expect(await batch.refresh()).toBe('running'); // an expired reservation is no reason to stop
    const count = server.admissions.length;
    await batch.refresh();
    expect(server.extends).toHaveLength(1);
    expect(server.admissions).toHaveLength(count);
  });

  it('keeps the cost of a forgotten batch', async () => {
    const fake = new FakeBatches();
    const { ug, facts } = await setup();
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a', 'b'));
    await batch.forget();
    expect(await openai(ug).batches(sdk('openai', fake))).toEqual([]);
    await expect(batch.refresh()).rejects.toThrow(/settled/);
    expect((await facts.finished()).map((f) => f['outcome'])).toEqual(['uncertain', 'uncertain']);
  });

  it('does not account for repeated and foreign results', async () => {
    const fake = new FakeBatches({ state: 'done' });
    const { ug, facts } = await setup();
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a'));
    await batch.wait({ pollMs: 1 });
    const job = [...fake.jobs.values()][0]!;
    job.requests.push(job.requests[0]!, { ...job.requests[0]!, custom_id: 'other' });
    await batch.refresh();
    const outcomes: unknown[] = [];
    for await (const item of batch.results()) outcomes.push(item.outcome);
    expect(outcomes).toEqual([null, 'reported', null]);
    expect(await facts.finished()).toHaveLength(1);
  });

  it('refuses requests that cannot be a batch', async () => {
    const fake = new FakeBatches();
    const { server, ug } = await setup();
    const api = sdk('openai', fake);
    const calls = openai(ug);
    const refusals: Array<[Array<[string, Record<string, unknown>]>, RegExp]> = [
      [[], /at least one/],
      [items('openai', 'a', 'a'), /own custom_id/],
      [[['a', { ...request('openai'), stream: true }]], /stream/],
    ];
    for (const [wrong, message] of refusals) {
      await expect(calls.submitBatch(api, wrong)).rejects.toThrow(message);
    }
    await expect(providerCalls(ug, 'groq').submitBatch(api, items('openai', 'a'))).rejects.toThrow(/not supported/);
    await expect(calls.submitBatch(api, items('openai', 'a'), { api: 'images' })).rejects.toThrow(/support chat/);
    await expect(calls.submitBatch({} as never, items('openai', 'a'))).rejects.toThrow(/official SDK client/);
    expect(server.admissions).toHaveLength(0);
    // Only the server knows that a model has no price. Nothing was sent to the provider.
    await expect(calls.submitBatch(api, [['a', { ...request('openai'), model: 'unknown' }]])).rejects.toBeInstanceOf(
      UnboundedRequest,
    );
    expect(server.holds.size).toBe(0);
    expect(fake.files.size).toBe(0);
  });

  it('refuses a Vertex client, other fields and several models for Gemini before reserving', async () => {
    const fake = new FakeBatches();
    const { server, ug } = await setup();
    const calls = google(ug);
    const vertex = Object.assign(sdk('google', fake), { vertexai: true });
    await expect(calls.submitBatch(vertex, items('google', 'a'))).rejects.toThrow(/Vertex/);
    const mixed: Array<[string, Record<string, unknown>]> = [
      ['a', request('google')],
      ['b', request('google', 'gemini-2.5-pro')],
    ];
    await expect(calls.submitBatch(sdk('google', fake), mixed)).rejects.toThrow(/same model/);
    await expect(
      calls.submitBatch(sdk('google', fake), [['a', { ...request('google'), tools: [] }]]),
    ).rejects.toThrow(/unknown Gemini request fields: tools/);
    expect(server.admissions).toHaveLength(0);
  });

  it('refuses an ephemeral client', async () => {
    const fake = new FakeBatches();
    const { ug } = await setup({ durability: 'ephemeral', failOpen: true, ship: true });
    await expect(openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a'))).rejects.toThrow(
      /durable spool directory/,
    );
  });

  it('writes the ticket and the intents before the creation request', async () => {
    const fake = new FakeBatches();
    const { ug, spool, facts } = await setup();
    const seen: Array<[number, number]> = [];
    fake.onRequest = async (method, path) => {
      if (method !== 'POST' || !path.endsWith('/batches')) return;
      const tickets = ticketFiles(spool).map(
        (name) => JSON.parse(readFileSync(join(ticketDirectory(spool), name), 'utf8')) as Json,
      );
      const intents = (await facts.read()).filter((fact) => fact['kind'] === 'attempt_intent');
      seen.push([tickets.length, intents.length]);
      expect(tickets[0]!['provider_batch_id']).toBeNull();
    };
    await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a', 'b'));
    expect(seen).toEqual([[1, 2]]);
  });

  it('reads an OpenAI result file as it arrives', async () => {
    const fake = new FakeBatches({ state: 'done' });
    const { ug } = await setup();
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a', 'café', 'b'));
    await batch.wait({ pollMs: 1 });
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    fake.contentOverride = (fileId) => {
      if (!fileId.endsWith('-out')) return null;
      const bytes = new TextEncoder().encode(fake.files.get(fileId)!);
      const cut = bytes.indexOf(0xc3) + 1; // inside the two bytes of "é", in the second line
      let step = 0;
      return new ReadableStream<Uint8Array>({
        async pull(controller) {
          if (step === 0) {
            controller.enqueue(bytes.slice(0, cut));
          } else {
            await gate;
            controller.enqueue(bytes.slice(cut));
            controller.close();
          }
          step += 1;
        },
      });
    };
    const reading = batch.results();
    expect(((await reading.next()).value as BatchItem).customId).toBe('b');
    release();
    const rest: string[] = [];
    for await (const item of reading) rest.push(item.customId);
    expect(rest).toEqual(['café', 'a']);
    expect(batch.outcomes).toEqual({ reported: 3 });
  });

  it('gives up waiting after the timeout and stops on an abort signal', async () => {
    const fake = new FakeBatches();
    const { ug } = await setup();
    const batch = await openai(ug).submitBatch(sdk('openai', fake), items('openai', 'a'));
    await expect(batch.wait({ pollMs: 5, timeoutMs: 20 })).rejects.toMatchObject({ name: 'TimeoutError' });
    const controller = new AbortController();
    const waiting = batch.wait({ pollMs: 10_000, signal: controller.signal });
    setTimeout(() => controller.abort(new Error('stop')), 20);
    await expect(waiting).rejects.toThrow('stop');
  });

  it('does not trust a provider by default', async () => {
    expect((await setup()).ug.trustBatchResults).toBe(false);
  });

  it('settles a batch from a ticket that the Python SDK wrote', async () => {
    const fake = new FakeBatches({ state: 'done' });
    const { ug, spool, facts } = await setup();
    const id = '019b4a1c-7e2a-7c3e-9d41-5a6b7c8d9e0f';
    mkdirSync(ticketDirectory(spool), { recursive: true });
    writeFileSync(join(ticketDirectory(spool), `${id}.json`), PYTHON_TICKET);
    fake.files.set('file-py', '');
    fake.jobs.set('batch_py_1', {
      id: 'batch_py_1',
      body: { endpoint: '/v1/chat/completions', input_file_id: 'file-py', metadata: { usagegate_batch: id } },
      requests: ['a', 'b'].map((custom_id) => ({ custom_id, body: { model: 'gpt-4o-mini' } })),
    });
    const [batch] = await openai(ug).batches(sdk('openai', fake));
    expect(batch!.id).toBe(id);
    expect(batch!.providerBatchId).toBe('batch_py_1');
    await batch!.wait({ pollMs: 1 });
    expect(await batch!.settle()).toEqual({ reported: 2 });
    const all = await facts.read();
    const done = all.filter((fact) => fact['kind'] === 'attempt_finished');
    expect(done.map((fact) => fact['reservation_id'])).toEqual(Array(2).fill('019b4a1c-7e2b-7a10-8b52-1c2d3e4f5a6b'));
    expect(done.map((fact) => fact['intent_id']).sort()).toEqual([
      '019b4a1c-7e2b-7b21-9c63-2d3e4f5a6b7c',
      '019b4a1c-7e2b-7c32-8d74-3e4f5a6b7c8d',
    ]);
    expect(done[0]!['report'].occurred_at).toBe('2026-12-22T09:41:07.123000+00:00');
    expect(done.find((fact) => fact['attempt_no'] === 1)!['report'].requested).toEqual({ service_tier: 'default' });
    expect(done.find((fact) => fact['attempt_no'] === 2)!['report'].requested).toEqual({});
    expect(all.at(-1)).toMatchObject({ kind: 'reservation_settled', sequence: 5, attempts: 2, tags: { customer: 'c-1', team: 'search' } });
    expect(ticketFiles(spool)).toEqual([]);
  });
});
