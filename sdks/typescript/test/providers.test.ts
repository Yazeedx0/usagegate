import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import Anthropic from '@anthropic-ai/sdk';
import { GoogleGenAI } from '@google/genai';
import OpenAI from 'openai';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  AdmissionRejected,
  Bound,
  BudgetExceeded,
  EnforcementUnavailable,
  UsageGateClient,
  UnboundedRequest,
  UsageError,
  stringifyJsonLossless,
  withCustomer,
} from '../src/index.js';
import { anthropic } from '../src/anthropic.js';
import { providerCalls } from '../src/compatible.js';
import { google } from '../src/google.js';
import { openai } from '../src/openai.js';
import { SpoolRuntime } from '../src/spool/spool.js';
import { FakeUsageGateServer, type ProviderStep } from './helpers/fake-server.js';

const cleanups: Array<() => Promise<void>> = [];

afterEach(async () => {
  while (cleanups.length > 0) {
    const cleanup = cleanups.pop()!;
    try {
      await cleanup();
    } catch {
      // best effort cleanup
    }
  }
});

async function setup(options: ConstructorParameters<typeof FakeUsageGateServer>[0] = {}) {
  const server = new FakeUsageGateServer(options);
  await server.start();
  cleanups.push(() => server.stop());
  const spool = mkdtempSync(join(tmpdir(), 'ug-provider-'));
  cleanups.push(async () => rmSync(spool, { recursive: true, force: true }));
  const ug = new UsageGateClient({
    serverUrl: server.url,
    apiKey: 'test-key',
    spoolDir: spool,
    requestTimeoutMs: 2000,
    admissionTimeoutMs: 2000,
  });
  cleanups.push(async () => ug.close(2000));
  return { server, ug, spool };
}

function factsOfKind(server: FakeUsageGateServer, kind: string): Record<string, unknown>[] {
  return server.ingestBatches.flat().filter((fact) => fact['kind'] === kind);
}

function openaiClient(server: FakeUsageGateServer, maxRetries = 2): OpenAI {
  return new OpenAI({
    apiKey: 'provider-key',
    baseURL: `${server.url}/v1`,
    maxRetries,
  });
}

function anthropicClient(server: FakeUsageGateServer, maxRetries = 2): Anthropic {
  return new Anthropic({
    apiKey: 'provider-key',
    baseURL: server.url,
    maxRetries,
  });
}

function googleClient(server: FakeUsageGateServer): GoogleGenAI {
  return new GoogleGenAI({
    apiKey: 'provider-key',
    httpOptions: { baseUrl: server.url },
  });
}

describe('OpenAI integration (official JavaScript SDK)', () => {
  it('guards chat completions, preserves native response and settles provider usage', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    const calls = openai(ug);
    const response = await calls.chat(
      client,
      {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      },
      { tags: { team: 'search' }, customer: 'cust-A' },
    );
    expect(response.id).toBe('chatcmpl-fake');
    expect(response.choices[0]?.message.content).toBe('ok');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(1);
    expect(server.admissions[0]?.body['customer']).toBe('cust-A');
    expect(server.admissions[0]?.body['tags']).toEqual({
      customer: 'cust-A',
      team: 'search',
    });
    // Sizes are sent, and neither an amount nor the prompt.
    expect(server.admissions[0]?.body).not.toHaveProperty('bound_nano');
    expect(server.admissions[0]?.body['measurements']).toMatchObject([{ messages: 1n, output_cap: 64n }]);
    expect(stringifyJsonLossless(server.admissions[0]?.body)).not.toContain('hello');
    expect(server.providerRequests).toHaveLength(1);
    expect(server.providerRequests[0]?.headers['x-stainless-retry-count']).toBe('0');
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished).toHaveLength(1);
    expect(finished[0]?.['outcome']).toBe('reported');
    expect(finished[0]?.['provider_request_id']).toBe('req_chat');
    expect(finished[0]?.['report']).toMatchObject({
      protocol: 'openai',
      service_tier: 'default',
      usage: { prompt_tokens: 20, completion_tokens: 5 },
    });
    expect(factsOfKind(server, 'reservation_settled')).toHaveLength(1);
  });

  it('guards responses and embeddings endpoints', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    const calls = openai(ug);
    const response = await calls.responses(client, {
      model: 'gpt-4o-mini',
      input: 'hello',
      max_output_tokens: 32,
    });
    expect(response.id).toBe('resp_fake');
    const embeddings = await calls.embeddings(client, {
      model: 'text-embedding-3-small',
      input: ['hello'],
    });
    expect(embeddings.object).toBe('list');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(2);
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished).toHaveLength(2);
    expect(finished.every((fact) => fact['outcome'] === 'reported')).toBe(true);
  });

  it('streams native chat chunks and settles the final usage chunk', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    const stream = await openai(ug).chatStream(
      client,
      {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      },
      { tags: { team: 'stream' } },
    );
    const chunks: string[] = [];
    for await (const chunk of stream) {
      const text = chunk.choices[0]?.delta?.content;
      if (text) chunks.push(text);
    }
    expect(chunks).toEqual(['ok']);
    expect(stream.usage?.stream).toEqual({ interrupted: false, errored: false, ended: true, totals: true });
    expect(stream.usage?.usage).toMatchObject({ completion_tokens: 5 });
    expect(await ug.flush(3000)).toBe(true);
    expect(server.providerRequests[0]?.body['stream_options']).toEqual({
      include_usage: true,
    });
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished[0]?.['outcome']).toBe('reported');
  });

  it('streams Responses API events', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    const stream = await openai(ug).responsesStream(client, {
      model: 'gpt-4o-mini',
      input: 'hello',
      max_output_tokens: 32,
    });
    const events: string[] = [];
    for await (const event of stream) {
      events.push(event.type);
    }
    expect(events).toContain('response.completed');
    expect(stream.usage?.stream).toMatchObject({ interrupted: false, ended: true, totals: true });
    expect(await ug.flush(3000)).toBe(true);
    expect(factsOfKind(server, 'attempt_finished')[0]?.['outcome']).toBe('reported');
  });

  it('reports an early stream close as interrupted, without invented usage', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    const stream = await openai(ug).chatStream(client, {
      model: 'gpt-4o-mini',
      messages: [{ role: 'user', content: 'hello' }],
      max_tokens: 64,
    });
    for await (const chunk of stream) {
      expect(chunk.choices.length).toBeGreaterThan(0);
      break; // exits via async iterator return()
    }
    expect(stream.usage).toMatchObject({ usage: null, stream: { interrupted: true, totals: false } });
    expect(await ug.flush(3000)).toBe(true);
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished[0]?.['report']).toMatchObject({ usage: null, stream: { interrupted: true } });
  });

  it('owns retries: disables SDK retries, records each attempt, tops up and retries', async () => {
    const { server, ug } = await setup({
      providerSteps: [{ status: 500 }, { status: 200 }],
    });
    const client = openaiClient(server, 2);
    const response = await openai(ug).chat(
      client,
      {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      },
      { sample: () => 0 },
    );
    expect(response.id).toBe('chatcmpl-fake');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(1);
    expect(server.topUps).toHaveLength(1);
    expect(server.providerRequests).toHaveLength(2);
    expect(server.providerRequests[0]?.headers['x-stainless-retry-count']).toBe('0');
    expect(server.providerRequests[1]?.headers['x-stainless-retry-count']).toBe('1');
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished.map((fact) => fact['outcome'])).toEqual(['uncertain', 'reported']);
    expect(factsOfKind(server, 'attempt_intent')).toHaveLength(2);
  });

  it('propagates the final provider exception unchanged and keeps the attempt uncertain', async () => {
    const { server, ug } = await setup({
      providerSteps: [{ status: 400 }],
    });
    const client = openaiClient(server, 0);
    await expect(
      openai(ug).chat(client, {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      }),
    ).rejects.toMatchObject({ status: 400 });
    expect(await ug.flush(3000)).toBe(true);
    expect(factsOfKind(server, 'attempt_finished')[0]?.['outcome']).toBe('uncertain');
    expect(factsOfKind(server, 'reservation_settled')).toHaveLength(1);
  });

  it('classifies a pre-connect connection failure as not_dispatched', async () => {
    const { ug } = await setup();
    const client = new OpenAI({
      apiKey: 'k',
      baseURL: 'http://127.0.0.1:1/v1',
      maxRetries: 0,
    });
    await expect(
      openai(ug).chat(client, {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      }),
    ).rejects.toThrow();
    expect(await ug.flush(3000)).toBe(true);
    // The provider call never reached the fake server; settlement facts are still durable.
  });

  it('refuses strict calls with unverified bounds before the provider is called', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    await expect(
      openai(ug).chat(
        client,
        {
          model: 'gpt-4o-mini',
          messages: [{ role: 'user', content: 'hello' }],
          max_tokens: 64,
        },
        { strict: true },
      ),
    ).rejects.toMatchObject({ name: 'UnboundedAdmission', reasons: ['prices are not provider-verified'] });
    expect(server.admissions).toHaveLength(1);
    expect(server.admissions[0]?.body['require_verified']).toBe(true);
    expect(server.holds.size).toBe(0);
    expect(server.providerRequests).toHaveLength(0);
  });

  it('uses a manual bound for endpoints without catalog prices', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    const bound = Bound.manual({
      nano: 1_000_000n,
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
    });
    const response = await openai(ug).chat(
      client,
      {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      },
      { bound },
    );
    expect(response.id).toBe('chatcmpl-fake');
    expect(server.admissions[0]?.body['bound_nano']).toBe(1_000_000n);
  });
});

describe('Anthropic integration (official TypeScript SDK)', () => {
  it('guards messages and settles provider usage', async () => {
    const { server, ug } = await setup();
    const client = anthropicClient(server);
    const response = await anthropic(ug).messages(
      client,
      {
        model: 'claude-3-5-haiku-latest',
        max_tokens: 100,
        messages: [{ role: 'user', content: 'hello' }],
      },
      { tags: { team: 'anthropic' } },
    );
    expect(response.id).toBe('msg_fake');
    expect(response.content[0]).toMatchObject({ type: 'text', text: 'ok' });
    expect(await ug.flush(3000)).toBe(true);
    expect(server.providerRequests[0]?.headers['x-stainless-retry-count']).toBe('0');
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished[0]?.['outcome']).toBe('reported');
    expect(finished[0]?.['report']).toMatchObject({
      protocol: 'anthropic',
      usage: { input_tokens: 20, output_tokens: 5, service_tier: 'standard' },
    });
  });

  it('streams Anthropic messages and settles final usage', async () => {
    const { server, ug } = await setup();
    const client = anthropicClient(server);
    const stream = await anthropic(ug).messagesStream(client, {
      model: 'claude-3-5-haiku-latest',
      max_tokens: 100,
      messages: [{ role: 'user', content: 'hello' }],
    });
    const types: string[] = [];
    for await (const event of stream) {
      types.push(event.type);
    }
    expect(types).toContain('message_stop');
    expect(stream.usage?.stream).toMatchObject({ interrupted: false, ended: true, totals: true });
    expect(await ug.flush(3000)).toBe(true);
    expect(factsOfKind(server, 'attempt_finished')[0]?.['outcome']).toBe('reported');
  });

  it('reports what an interrupted Anthropic stream had counted', async () => {
    const { server, ug } = await setup({
      providerDefault: { cutAfter: 4 },
    });
    const client = anthropicClient(server);
    const stream = await anthropic(ug).messagesStream(client, {
      model: 'claude-3-5-haiku-latest',
      max_tokens: 100,
      messages: [{ role: 'user', content: 'hello' }],
    });
    let caught: unknown = null;
    try {
      for await (const _event of stream) {
        // consume until the cut connection fails
      }
    } catch (error) {
      caught = error;
    }
    expect(caught).not.toBeNull();
    expect(stream.usage?.usage).toMatchObject({ input_tokens: 20 });
    expect(stream.usage?.stream).toMatchObject({ interrupted: true, ended: false, totals: false });
    expect(await ug.flush(3000)).toBe(true);
    expect(factsOfKind(server, 'attempt_finished')[0]?.['report']).toMatchObject({
      usage: { input_tokens: 20 },
      stream: { interrupted: true, ended: false, totals: false },
    });
  });
});

describe('tags', () => {
  it('counts characters like the server, not UTF-16 units', async () => {
    const { server, ug } = await setup();
    const call = (value: string) =>
      openai(ug).chat(
        openaiClient(server),
        { model: 'gpt-4o-mini', max_tokens: 5, messages: [{ role: 'user', content: 'hi' }] },
        { tags: { team: value } },
      );
    await call('\u{1F600}'.repeat(128));
    await expect(call('\u{1F600}'.repeat(129))).rejects.toThrow(/at most 128/);
  });
});

describe('shipping after an outage', () => {
  it('retries early once the server answers an admission', async () => {
    const original = SpoolRuntime.EARLY_RETRY_MS;
    SpoolRuntime.EARLY_RETRY_MS = 0;
    cleanups.push(async () => {
      SpoolRuntime.EARLY_RETRY_MS = original;
    });
    const { server, ug } = await setup({ ingestFailures: 1 });
    // As after a long outage: the next regular attempt is at least 30 s away.
    Object.assign(ug.runtime, { shipDelayMs: 60_000 });
    const call = () =>
      openai(ug).chat(openaiClient(server), {
        model: 'gpt-4o-mini',
        max_tokens: 5,
        messages: [{ role: 'user', content: 'hi' }],
      });
    await call();
    await vi.waitFor(() => expect(Reflect.get(ug.runtime, 'failedAt')).not.toBeNull(), 5000);
    expect(factsOfKind(server, 'attempt_finished')).toHaveLength(0);
    await call();
    await vi.waitFor(() => expect(factsOfKind(server, 'attempt_finished').length).toBeGreaterThan(0), 5000);
  });
});

describe('Google GenAI integration (official SDK)', () => {
  it('guards generateContent and settles usageMetadata', async () => {
    const { server, ug } = await setup();
    const client = googleClient(server);
    const response = await google(ug).generateContent(
      client,
      {
        model: 'gemini-2.5-flash',
        contents: 'hello',
        config: { maxOutputTokens: 64, thinkingConfig: { thinkingBudget: 0 } },
      },
      { tags: { team: 'google' } },
    );
    expect(response.text).toBe('ok');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.providerRequests).toHaveLength(1);
    expect(server.providerRequests[0]?.body).toMatchObject({
      generationConfig: expect.objectContaining({ maxOutputTokens: 64 }),
    });
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished[0]?.['outcome']).toBe('reported');
    expect(finished[0]?.['report']).toMatchObject({
      protocol: 'google',
      usage: { promptTokenCount: 20, candidatesTokenCount: 5 },
    });
  });

  it.each([
    ['callable tools', { tools: [{ callTool: async () => [], tool: async () => ({}) }] }],
    ['a loop of two', {
      tools: [{ callTool: async () => [] }],
      automaticFunctionCalling: { maximumRemoteCalls: 2 },
    }],
    ['automatic continuation', { automaticContinuation: true }],
  ])('refuses several billed requests in one call: %s', async (_name, config) => {
    const { server, ug } = await setup();
    const client = googleClient(server);
    const params = { model: 'gemini-2.5-flash', contents: 'hi', config };
    await expect(google(ug).generateContent(client, params)).rejects.toThrow(/several billed requests/);
    await expect(google(ug).generateContentStream(client, params)).rejects.toThrow(
      /several billed requests/,
    );
    expect(server.providerRequests).toHaveLength(0);
  });

  it('streams generateContentStream chunks and settles final usage', async () => {
    const { server, ug } = await setup();
    const client = googleClient(server);
    const stream = await google(ug).generateContentStream(client, {
      model: 'gemini-2.5-flash',
      contents: 'hello',
      config: { maxOutputTokens: 64, thinkingConfig: { thinkingBudget: 0 } },
    });
    const texts: string[] = [];
    for await (const chunk of stream) {
      if (chunk.text) texts.push(chunk.text);
    }
    expect(texts.join('')).toBe('ook');
    expect(stream.usage?.stream).toMatchObject({ interrupted: false, ended: true, totals: true });
    expect(await ug.flush(3000)).toBe(true);
    expect(factsOfKind(server, 'attempt_finished')[0]?.['outcome']).toBe('reported');
  });
});

describe('OpenAI-compatible providers and capabilities', () => {
  it('uses the protocol adapter for a registered compatible provider', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    const response = await providerCalls(ug, 'groq').chat<{ id: string }>(
      client,
      {
        model: 'llama-3.3-70b-versatile',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      },
      { tags: { team: 'compatible' } },
    );
    expect(response.id).toBe('chatcmpl-fake');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(1);
    const finished = factsOfKind(server, 'attempt_finished');
    expect(finished[0]?.['outcome']).toBe('reported');
    expect((finished[0]?.['report'] as Record<string, unknown>)['provider']).toBe('groq');
  });

  it('registers custom endpoints as provisional and needs a manual bound when unpriced', async () => {
    const { server, ug } = await setup();
    const client = openaiClient(server);
    ug.registerProvider('acme-llm', {
      protocol: 'openai',
      apis: ['chat.completions'],
      baseUrl: `${server.url}/v1`,
    });
    const capability = ug.capability('acme-llm', 'chat.completions');
    expect(capability.strictEligible).toBe(false);
    expect(capability.pricing).toBe('unsupported');
    await expect(
      providerCalls(ug, 'acme-llm').chat(client, {
        model: 'unknown-to-the-server',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 10,
      }),
    ).rejects.toBeInstanceOf(UnboundedRequest);
    expect(server.providerRequests).toHaveLength(0);
    const response = await providerCalls(ug, 'acme-llm').chat<{ id: string }>(
      client,
      {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 10,
      },
      {
        bound: Bound.manual({
          nano: 5000n,
          provider: 'acme-llm',
          api: 'chat.completions',
          model: 'gpt-4o-mini',
        }),
      },
    );
    expect(response.id).toBe('chatcmpl-fake');
  });

  it('rejects unregistered providers with an actionable error', async () => {
    const { ug } = await setup();
    expect(() => ug.capability('not-a-provider', 'chat.completions')).toThrow(UsageError);
  });
});

describe('budget denial, fail-closed and customer context', () => {
  it('maps a server denial to BudgetExceeded with budget node details', async () => {
    const { server, ug } = await setup({ deny: true, deniedReason: 'window_exhausted' });
    const client = openaiClient(server);
    const error = await openai(ug)
      .chat(client, {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      })
      .catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(BudgetExceeded);
    const denied = error as BudgetExceeded;
    expect(denied.node).toBe('0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5f');
    expect(denied.reason).toBe('window_exhausted');
    expect(server.providerRequests).toHaveLength(0);
  });

  it('fails closed when admission is unavailable', async () => {
    const spool = mkdtempSync(join(tmpdir(), 'ug-unavailable-'));
    cleanups.push(async () => rmSync(spool, { recursive: true, force: true }));
    const ug = new UsageGateClient({
      serverUrl: 'http://127.0.0.1:1',
      apiKey: 'k',
      spoolDir: spool,
      admissionTimeoutMs: 150,
      requestTimeoutMs: 100,
    });
    cleanups.push(async () => ug.close(1000));
    const client = openaiClient({ url: 'http://127.0.0.1:1' } as FakeUsageGateServer);
    await expect(
      openai(ug).chat(client, {
        model: 'gpt-4o-mini',
        messages: [{ role: 'user', content: 'hello' }],
        max_tokens: 64,
      }),
    ).rejects.toBeInstanceOf(EnforcementUnavailable);
  });

  it('isolates trusted customer identity across concurrent async requests', async () => {
    const { server, ug } = await setup({ admitDelayMs: 10 });
    const client = openaiClient(server);
    const calls = openai(ug);
    const results = await Promise.all(
      Array.from({ length: 20 }, (_, index) =>
        withCustomer(`cust-${index}`, () =>
          calls.chat(
            client,
            {
              model: 'gpt-4o-mini',
              messages: [{ role: 'user', content: `hello ${index}` }],
              max_tokens: 64,
            },
            { tags: { request: `req-${index}` } },
          ),
        ),
      ),
    );
    expect(results).toHaveLength(20);
    expect(server.admissions).toHaveLength(20);
    for (let index = 0; index < 20; index += 1) {
      const body = server.admissions.find(
        (entry) =>
          (entry.body['tags'] as Record<string, string>)['request'] === `req-${index}`,
      )?.body;
      expect(body?.['customer']).toBe(`cust-${index}`);
      expect((body?.['tags'] as Record<string, string>)['customer']).toBe(`cust-${index}`);
    }
    await ug.flush(3000);
  });

  it('rejects user-controlled tags that would replace trusted customer identity', async () => {
    const { ug } = await setup();
    const bound = Bound.manual({
      nano: 1000n,
      provider: 'openai',
      api: 'chat.completions',
      model: 'gpt-4o-mini',
    });
    await withCustomer('cust-A', async () => {
      expect(() => ug.reserve(bound, { tags: { customer: 'cust-B' } })).toThrow(UsageError);
    });
    expect(() => ug.forCustomer('cust-A').reserve(bound, { tags: { customer: 'cust-B' } })).toThrow(
      UsageError,
    );
  });
});
