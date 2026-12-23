import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { APICallError, generateText, jsonSchema, stepCountIs, streamText, tool, wrapLanguageModel } from 'ai';
import OpenAI from 'openai';
import { afterEach, describe, expect, it } from 'vitest';

import {
  Bound,
  UsageGateClient,
  withCustomer,
} from '../src/index.js';
import { openai } from '../src/openai.js';
import { usagegateMiddleware } from '../src/vercel.js';
import { FakeUsageGateServer } from './helpers/fake-server.js';

const cleanups: Array<() => Promise<void>> = [];
afterEach(async () => {
  while (cleanups.length > 0) {
    try {
      await cleanups.pop()!();
    } catch {
      // ignore cleanup errors
    }
  }
});

async function setup() {
  const server = new FakeUsageGateServer({
    providerDefault: { inputTokens: 20, outputTokens: 5, serviceTier: 'default' },
  });
  await server.start();
  cleanups.push(() => server.stop());
  const spool = mkdtempSync(join(tmpdir(), 'ug-vercel-'));
  cleanups.push(async () => rmSync(spool, { recursive: true, force: true }));
  const ug = new UsageGateClient({
    serverUrl: server.url,
    apiKey: 'k',
    spoolDir: spool,
    admissionTimeoutMs: 2000,
    requestTimeoutMs: 2000,
  });
  cleanups.push(async () => ug.close(2000));
  return { server, ug };
}

function usage() {
  return {
    inputTokens: { total: 20, noCache: 20, cacheRead: 0, cacheWrite: 0 },
    outputTokens: { total: 5, text: 5, reasoning: 0 },
    raw: { service_tier: 'default' },
  };
}

function fakeModel(options: {
  readonly stream?: boolean;
  readonly failFirst?: boolean;
  readonly toolFirst?: boolean;
  readonly innerCall?: (options: Record<string, unknown>) => Promise<unknown>;
} = {}) {
  let calls = 0;
  const result = () => ({
    content: options.toolFirst
      ? [
          {
            type: 'tool-call',
            toolCallId: 'call-1',
            toolName: 'lookup',
            input: JSON.stringify({ value: 'x' }),
          },
        ]
      : [{ type: 'text', text: 'hello from vercel' }],
    finishReason: options.toolFirst ? { unified: 'tool-calls', raw: 'tool_calls' } : { unified: 'stop', raw: 'stop' },
    usage: usage(),
    warnings: [],
  });
  return {
    specificationVersion: 'v4' as const,
    provider: 'openai.chat',
    modelId: 'gpt-4o-mini',
    supportedUrls: {},
    async doGenerate(params: Record<string, unknown>) {
      calls += 1;
      if (options.failFirst && calls === 1) {
        throw new APICallError({
          message: 'scripted provider failure',
          url: 'http://provider.invalid',
          requestBodyValues: {},
          statusCode: 500,
          responseBody: '{"error":{"message":"scripted provider failure"}}',
          isRetryable: true,
          responseHeaders: { 'retry-after': '0' },
        });
      }
      if (options.innerCall !== undefined) {
        await options.innerCall(params);
      }
      if (options.toolFirst) {
        return result();
      }
      return result();
    },
    async doStream() {
      const payload = result();
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue({ type: 'stream-start', warnings: [] });
          controller.enqueue({ type: 'text-start', id: 'text-1' });
          controller.enqueue({ type: 'text-delta', id: 'text-1', delta: 'hello from vercel' });
          controller.enqueue({ type: 'text-end', id: 'text-1' });
          controller.enqueue({
            type: 'finish',
            finishReason: { unified: 'stop', raw: 'stop' },
            usage: payload.usage,
          });
          controller.close();
        },
      });
      return { stream, request: {}, response: {} };
    },
  };
}

describe('Vercel AI SDK integration', () => {
  it('meters generateText through wrapLanguageModel middleware', async () => {
    const { server, ug } = await setup();
    const model = wrapLanguageModel({
      model: fakeModel() as never,
      middleware: usagegateMiddleware(ug, { tags: { framework: 'vercel' } }),
    });
    const result = await generateText({
      model: model as never,
      prompt: 'hello',
      maxOutputTokens: 32,
      maxRetries: 0,
    });
    expect(result.text).toBe('hello from vercel');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(1);
    expect(server.admissions[0]?.body['tags']).toEqual({ framework: 'vercel' });
    const finished = server.ingestBatches.flat().filter((fact) => fact['kind'] === 'attempt_finished');
    expect(finished).toHaveLength(1);
    expect(finished[0]?.['outcome']).toBe('reported');
    expect(finished[0]?.['report']).toMatchObject({
      provider: 'openai',
      protocol: 'ai-sdk',
      usage: { aiSdk: { inputTokens: { total: 20 }, outputTokens: { total: 5 } } },
    });
  });

  it('meters streamText and settles the finish part usage', async () => {
    const { server, ug } = await setup();
    const model = wrapLanguageModel({
      model: fakeModel({ stream: true }) as never,
      middleware: usagegateMiddleware(ug),
    });
    const result = streamText({
      model: model as never,
      prompt: 'hello',
      maxOutputTokens: 32,
      maxRetries: 0,
    });
    expect(await result.text).toBe('hello from vercel');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(1);
    const finished = server.ingestBatches.flat().filter((fact) => fact['kind'] === 'attempt_finished');
    expect(finished[0]?.['outcome']).toBe('reported');
  });

  it('observes AI SDK retries as separate reservations and attempts', async () => {
    const { server, ug } = await setup();
    const model = wrapLanguageModel({
      model: fakeModel({ failFirst: true }) as never,
      middleware: usagegateMiddleware(ug),
    });
    const result = await generateText({
      model: model as never,
      prompt: 'hello',
      maxOutputTokens: 32,
      maxRetries: 1,
    });
    expect(result.text).toBe('hello from vercel');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(2);
    const finished = server.ingestBatches.flat().filter((fact) => fact['kind'] === 'attempt_finished');
    expect(finished).toHaveLength(2);
    expect(finished.map((fact) => fact['outcome'])).toEqual(['uncertain', 'reported']);
  });

  it('uses trusted customer context and rejects conflicting tags', async () => {
    const { server, ug } = await setup();
    const model = wrapLanguageModel({
      model: fakeModel() as never,
      middleware: usagegateMiddleware(ug),
    });
    await withCustomer('cust-vercel', () =>
      generateText({ model: model as never, prompt: 'hello', maxOutputTokens: 32, maxRetries: 0 }),
    );
    expect(server.admissions[0]?.body['customer']).toBe('cust-vercel');
    const conflicting = wrapLanguageModel({
      model: fakeModel() as never,
      middleware: usagegateMiddleware(ug, { tags: { customer: 'someone-else' } }),
    });
    await expect(
      withCustomer('cust-vercel', () =>
        generateText({ model: conflicting as never, prompt: 'hello', maxOutputTokens: 32, maxRetries: 0 }),
      ),
    ).rejects.toThrow();
  });

  it('prevents duplicate metering when a guarded provider call runs inside middleware', async () => {
    const { server, ug } = await setup();
    const providerClient = new OpenAI({ apiKey: 'k', baseURL: `${server.url}/v1`, maxRetries: 0 });
    const calls = openai(ug);
    const model = wrapLanguageModel({
      model: fakeModel({
        innerCall: async () => {
          const response = await calls.chat(providerClient, {
            model: 'gpt-4o-mini',
            messages: [{ role: 'user', content: 'inner call' }],
            max_tokens: 16,
          });
          return response;
        },
      }) as never,
      middleware: usagegateMiddleware(ug),
    });
    const result = await generateText({
      model: model as never,
      prompt: 'hello',
      maxOutputTokens: 32,
      maxRetries: 0,
    });
    expect(result.text).toBe('hello from vercel');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(1);
    expect(server.providerRequests).toHaveLength(1);
    const finished = server.ingestBatches.flat().filter((fact) => fact['kind'] === 'attempt_finished');
    expect(finished).toHaveLength(1);
  });

  it('meters multi-step tool execution as one admission per step', async () => {
    const { server, ug } = await setup();
    let step = 0;
    const model = {
      specificationVersion: 'v4' as const,
      provider: 'openai.chat',
      modelId: 'gpt-4o-mini',
      supportedUrls: {},
      async doGenerate() {
        step += 1;
        if (step === 1) {
          return {
            content: [
              {
                type: 'tool-call',
                toolCallId: 'call-1',
                toolName: 'lookup',
                input: JSON.stringify({ value: 'x' }),
              },
            ],
            finishReason: { unified: 'tool-calls', raw: 'tool_calls' },
            usage: usage(),
            warnings: [],
          };
        }
        return {
          content: [{ type: 'text', text: 'final answer' }],
          finishReason: { unified: 'stop', raw: 'stop' },
          usage: usage(),
          warnings: [],
        };
      },
      async doStream() {
        throw new Error('not used');
      },
    };
    const wrapped = wrapLanguageModel({
      model: model as never,
      middleware: usagegateMiddleware(ug),
    });
    const result = await generateText({
      model: wrapped as never,
      prompt: 'use the tool',
      maxOutputTokens: 64,
      maxRetries: 0,
      tools: {
        lookup: tool({
          description: 'Lookup a value',
          inputSchema: jsonSchema({
            type: 'object',
            properties: { value: { type: 'string' } },
            required: ['value'],
          }),
          execute: async ({ value }: { value: string }) => ({ echoed: value }),
        }),
      },
      stopWhen: stepCountIs(2),
    });
    expect(result.text).toContain('final answer');
    expect(await ug.flush(3000)).toBe(true);
    expect(server.admissions).toHaveLength(2);
    const finished = server.ingestBatches.flat().filter((fact) => fact['kind'] === 'attempt_finished');
    expect(finished).toHaveLength(2);
  });

  it('supports an explicit manual bound for middleware calls', async () => {
    const { server, ug } = await setup();
    const model = wrapLanguageModel({
      model: fakeModel() as never,
      middleware: usagegateMiddleware(ug, {
        bound: Bound.manual({
          nano: 5000n,
          provider: 'openai',
          api: 'chat.completions',
          model: 'gpt-4o-mini',
        }),
      }),
    });
    await generateText({ model: model as never, prompt: 'hello', maxOutputTokens: 16, maxRetries: 0 });
    expect(server.admissions[0]?.body['bound_nano']).toBe(5000n);
  });
});
