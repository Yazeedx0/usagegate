import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';

import { createOpenAI } from '@ai-sdk/openai';
import { Agent } from '@mastra/core/agent';
import { createTool } from '@mastra/core/tools';
import { BudgetExceeded, UsageGateClient } from 'usagegate-sdk';
import { usagegateMiddleware } from 'usagegate-sdk/vercel';
import { generateText, streamText, wrapLanguageModel } from 'ai';
import { z } from 'zod';

import { FakeUsageGateServer } from '../../../sdks/typescript/test/helpers/fake-server.ts';

// The real OpenAI provider of the AI SDK, answered by `Provider` below instead of the network.

type Reply = 'text' | 'tool' | 'error';
const USAGE = { prompt_tokens: 20, completion_tokens: 5, total_tokens: 25 };

class Provider {
  requests = 0;
  private readonly script: Reply[];
  constructor(...script: Reply[]) {
    this.script = script;
  }

  readonly fetch = async (_url: unknown, init?: RequestInit): Promise<Response> => {
    this.requests += 1;
    const reply = this.script.shift() ?? 'text';
    if (reply === 'error') {
      return Response.json({ error: { type: 'server_error', message: 'scripted' } }, { status: 500 });
    }
    const base = { id: `chat-${this.requests}`, created: 1, model: 'gpt-4o-mini', service_tier: 'default' };
    const call = { id: 'call-1', type: 'function', function: { name: 'lookup', arguments: '{"city":"Amman"}' } };
    const message = reply === 'tool' ? { tool_calls: [{ index: 0, ...call }] } : { content: 'ok' };
    const finish_reason = reply === 'tool' ? 'tool_calls' : 'stop';
    if (!JSON.parse(String(init?.body)).stream) {
      const choice = { index: 0, message: { role: 'assistant', content: null, ...message }, finish_reason };
      return Response.json({ ...base, object: 'chat.completion', choices: [choice], usage: USAGE });
    }
    const events = [
      { choices: [{ index: 0, delta: { role: 'assistant', ...message }, finish_reason: null }] },
      { choices: [{ index: 0, delta: {}, finish_reason }] },
      { choices: [], usage: USAGE },
    ].map((event) => `data: ${JSON.stringify({ ...base, object: 'chat.completion.chunk', ...event })}\n\n`);
    return new Response(`${events.join('')}data: [DONE]\n\n`, { headers: { 'content-type': 'text/event-stream' } });
  };
}

async function setup(t: TestContext, provider: Provider, limitNano: bigint | null = null) {
  const server = new FakeUsageGateServer();
  server.limitNano = limitNano;
  await server.start();
  const spoolDir = mkdtempSync(join(tmpdir(), 'ug-frameworks-'));
  const ug = new UsageGateClient({ serverUrl: server.url, apiKey: 'k', spoolDir });
  t.after(async () => {
    await ug.close(2000);
    await server.stop();
    rmSync(spoolDir, { recursive: true, force: true });
  });
  const model = wrapLanguageModel({
    model: createOpenAI({ apiKey: 'k', fetch: provider.fetch as typeof fetch }).chat('gpt-4o-mini'),
    middleware: usagegateMiddleware(ug, { tags: { surface: 'test' } }),
  });
  /** Outcomes of all attempts, after checking that each request has exactly one. */
  const outcomes = async (): Promise<string[]> => {
    assert.ok(await ug.flush(5000));
    const finished = server.ingestBatches.flat().filter((fact) => fact['kind'] === 'attempt_finished');
    assert.equal(finished.length, provider.requests);
    assert.equal(server.admissions.length, provider.requests);
    return finished.map((fact) => String(fact['outcome'])).sort();
  };
  return { server, model, outcomes };
}

const lookup = createTool({
  id: 'lookup',
  description: 'Look up a city',
  inputSchema: z.object({ city: z.string() }),
  execute: async () => ({ weather: 'sunny' }),
});

const agent = (id: string, model: unknown, extra: object = {}): Agent =>
  new Agent({ id, name: id, instructions: 'Answer.', model: model as never, ...extra });
const modelSettings = { maxOutputTokens: 16 };

test('AI SDK: calls, streams and retries are separate attempts', async (t) => {
  const provider = new Provider('error');
  const { model, outcomes } = await setup(t, provider);
  assert.equal((await generateText({ model, prompt: 'hi', maxOutputTokens: 16, maxRetries: 1 })).text, 'ok');
  assert.equal(await streamText({ model, prompt: 'hi', maxOutputTokens: 16 }).text, 'ok');
  assert.equal(provider.requests, 3);
  assert.deepEqual(await outcomes(), ['reported', 'reported', 'uncertain']);
});

test('Mastra: a tool call is two metered steps, generated and streamed', async (t) => {
  const provider = new Provider('tool', 'text', 'tool', 'text');
  const { model, outcomes } = await setup(t, provider);
  const weather = agent('weather', model, { tools: { lookup } });
  assert.equal((await weather.generate('hi', { modelSettings, maxSteps: 3 })).text, 'ok');
  const stream = await weather.stream('hi', { modelSettings, maxSteps: 3 });
  assert.equal(await stream.text, 'ok');
  assert.equal(provider.requests, 4);
  assert.deepEqual(await outcomes(), Array(4).fill('reported'));
});

test('Mastra: agents running at the same time do not share or lose attempts', async (t) => {
  const provider = new Provider();
  const { model, outcomes } = await setup(t, provider);
  const names = ['a', 'b', 'c', 'd'];
  await Promise.all(names.map((name) => agent(name, model).generate('hi', { modelSettings })));
  assert.equal(provider.requests, 4);
  assert.deepEqual(await outcomes(), Array(4).fill('reported'));
});

test('Mastra: a denied call sends nothing', async (t) => {
  const provider = new Provider();
  const { model } = await setup(t, provider, 0n);
  await assert.rejects(agent('a', model).generate('hi', { modelSettings }), (error: unknown) => {
    for (let e = error; e instanceof Error; e = e.cause) if (e instanceof BudgetExceeded) return true;
    return false;
  });
  assert.equal(provider.requests, 0);
});
