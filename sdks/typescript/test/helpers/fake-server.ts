import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import { gunzipSync } from 'node:zlib';

import { parseJsonLossless, stringifyJsonLossless } from '../../src/index.js';
import { ENVELOPE_LIFETIME_MS, PRICES, price } from './fake-pricing.js';

export interface ProviderStep {
  readonly status?: number;
  readonly headers?: Record<string, string>;
  readonly delayMs?: number;
  readonly omitUsage?: boolean;
  readonly outputTokens?: number;
  readonly inputTokens?: number;
  readonly serviceTier?: string | null;
  readonly cutAfter?: number;
  readonly errorType?: string;
}

export interface RecordedAdmission {
  readonly body: Record<string, unknown>;
  readonly headers: Record<string, string | string[] | undefined>;
}

export interface RecordedFact {
  readonly [key: string]: unknown;
}

export interface FakeUsageGateOptions {
  readonly deny?: boolean;
  readonly deniedReason?: string;
  readonly admitDelayMs?: number;
  readonly admissionFailures?: number;
  readonly ingestFailures?: number;
  readonly providerSteps?: readonly ProviderStep[];
  readonly providerDefault?: ProviderStep;
  readonly lostAckOnce?: boolean;
  readonly control?: Partial<ControlState>;
  /** Null for a server of an earlier release, which only takes amounts. */
  readonly contracts?: string | null;
}

/** Failure policy and lease endpoints. The real ones are tested in test_client_leases.py. */
export interface ControlState {
  policy: string;
  amount: bigint;
  lifetimeMs: number;
  strict: boolean;
  suspended: boolean;
  selectorKeys: string[];
  /** Error code for grants and renewals. */
  refuse: string | null;
}

export class ControlServer {
  state: ControlState;
  readonly calls: Array<{ readonly path: string; readonly body: Record<string, unknown> }> = [];

  constructor(state: Partial<ControlState> = {}) {
    this.state = {
      policy: 'client_lease',
      amount: 10_000_000n,
      lifetimeMs: 600_000,
      strict: false,
      suspended: false,
      selectorKeys: ['team'],
      refuse: null,
      ...state,
    };
  }

  answer(path: string, rawBody: string): { readonly status: number; readonly text: string } {
    const body = JSON.parse(rawBody) as Record<string, unknown>;
    this.calls.push({ path, body });
    const { policy, amount, lifetimeMs, strict, suspended, selectorKeys, refuse } = this.state;
    const ok = (value: unknown) => ({ status: 200, text: stringifyJsonLossless(value) });
    if (path === '/v1/failure-policy') {
      const leased = policy === 'client_lease';
      return ok({
        policy,
        strict,
        suspended,
        lease_amount_nano: leased ? amount : null,
        lease_ttl_seconds: leased ? 600 : null,
        selector_keys: selectorKeys,
        prices: PRICES,
      });
    }
    if (refuse !== null) {
      return { status: 422, text: JSON.stringify({ error: { code: refuse, message: '' } }) };
    }
    return ok({
      lease_id: body['lease_id'] ?? path.split('/')[3],
      state: 'HELD',
      amount_nano: amount,
      lifetime_ms: lifetimeMs,
      expires_at: '2028-01-01T00:00:00+00:00',
      strict,
      selector_keys: selectorKeys,
      replay: false,
    });
  }

  count(suffix: string): number {
    return this.calls.filter((call) => call.path.endsWith(suffix)).length;
  }
}

const UNPRICED = {
  error: {
    code: 'unbounded_request',
    message: 'the cost of this request has no upper bound',
    reasons: ['the model has no price'],
  },
};

export class FakeUsageGateServer {
  readonly admissions: RecordedAdmission[] = [];
  readonly topUps: Array<Record<string, unknown>> = [];
  readonly extends: Array<Record<string, unknown>> = [];
  readonly ingestBatches: Array<RecordedFact[]> = [];
  readonly providerRequests: Array<{
    method: string;
    path: string;
    headers: Record<string, string | string[] | undefined>;
    body: Record<string, unknown>;
    rawBody: string;
  }> = [];
  readonly holds = new Map<string, bigint>();
  readonly control: ControlServer;
  /** True while the UsageGate API (not the provider) drops every connection. */
  down = false;
  /** Total hold the budgets can take. An admission that would exceed it is denied. */
  limitNano: bigint | null = null;
  /** Statuses for the next admission calls (admit, top-up, extend), before any decision. */
  readonly admissionStatuses: number[] = [];
  /** What the server says it reads. */
  contracts: string | null;
  private readonly options: FakeUsageGateOptions;
  private readonly providerQueue: ProviderStep[];
  private admissionFailuresLeft: number;
  private ingestFailuresLeft: number;
  private lostAcked = false;
  private server: Server | null = null;
  private port = 0;

  constructor(options: FakeUsageGateOptions = {}) {
    this.options = options;
    this.contracts = options.contracts === undefined ? 'measurement=1, report=1' : options.contracts;
    this.control = new ControlServer(options.control);
    this.providerQueue = [...(options.providerSteps ?? [])];
    this.admissionFailuresLeft = options.admissionFailures ?? 0;
    this.ingestFailuresLeft = options.ingestFailures ?? 0;
  }

  get url(): string {
    return `http://127.0.0.1:${this.port}`;
  }

  async start(): Promise<string> {
    const server = createServer((req, res) => {
      void this.handle(req, res);
    });
    this.server = server;
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    if (address === null || typeof address === 'string') throw new Error('no address');
    this.port = address.port;
    return this.url;
  }

  async stop(): Promise<void> {
    if (this.server === null) return;
    await new Promise<void>((resolve) => this.server!.close(() => resolve()));
    this.server = null;
  }

  private async readBody(req: IncomingMessage): Promise<Buffer> {
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(Buffer.from(chunk));
    return Buffer.concat(chunks);
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(Buffer.from(chunk));
    const raw = Buffer.concat(chunks);
    const url = new URL(req.url ?? '/', 'http://127.0.0.1');
    const path = url.pathname;

    const ownApi = /^\/v1\/(admissions|ingest|failure-policy|client-leases|quotes)/.exec(path)?.[1];
    if (ownApi !== undefined && this.contracts !== null) {
      res.setHeader('UsageGate-Contracts', this.contracts);
    }
    if (ownApi !== undefined && this.down) {
      req.socket.destroy();
      return;
    }
    if (ownApi === 'failure-policy' || ownApi === 'client-leases') {
      const { status, text } = this.control.answer(path, raw.toString('utf8'));
      res.writeHead(status, { 'content-type': 'application/json' });
      res.end(text);
      return;
    }
    const scripted = ownApi === 'admissions' ? this.admissionStatuses.shift() : undefined;
    if (scripted !== undefined) {
      res.writeHead(scripted, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: { code: 'scripted', message: 'scripted' } }));
      return;
    }

    if (path === '/v1/quotes') {
      const { provider, api, model, measurement } = JSON.parse(raw.toString('utf8'));
      const quoted = price(provider, api, model, measurement);
      res.writeHead(quoted === null ? 422 : 200, { 'content-type': 'application/json' });
      res.end(
        stringifyJsonLossless(
          quoted === null
            ? UNPRICED
            : {
                bound_nano: quoted.boundNano,
                bound_quality: quoted.quality,
                reasons: quoted.reasons,
                rates: null,
                model,
                input_tokens: 1,
                output_tokens: 1,
              },
        ),
      );
      return;
    }

    if (path === '/v1/admissions') {
      const body = parseJsonLossless(raw.toString('utf8'), { allIntegersAsBigInt: true }) as Record<string, unknown>;
      this.admissions.push({
        body,
        headers: { ...req.headers },
      });
      if (this.options.admitDelayMs) {
        await new Promise((resolve) => setTimeout(resolve, this.options.admitDelayMs));
      }
      if (this.admissionFailuresLeft > 0) {
        this.admissionFailuresLeft -= 1;
        res.writeHead(503, {
          'content-type': 'application/json',
          'retry-after': '0',
        });
        res.end(JSON.stringify({ error: { code: 'unavailable', message: 'unavailable' } }));
        return;
      }
      const reservationId = String(body['reservation_id']);
      const priced = this.priced(raw.toString('utf8'));
      if ('error' in priced) {
        res.writeHead(422, { 'content-type': 'application/json' });
        res.end(JSON.stringify(priced));
        return;
      }
      const { bound, answer } = priced;
      const deadline = new Date(Date.now() + 600_000).toISOString();
      const held = [...this.holds.values()].reduce((sum, value) => sum + value, 0n);
      if (this.options.deny || (this.limitNano !== null && held + bound > this.limitNano)) {
        const deniedNode = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5f';
        const denial = {
          reservation_id: reservationId,
          decision: 'denied',
          state: 'DENIED',
          hold_nano: bound,
          deadline: null,
          denied_node: deniedNode,
          denied_reason: this.options.deniedReason ?? 'insufficient_headroom',
          replay: false,
          ...answer,
        };
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(stringifyJsonLossless(denial));
        return;
      }
      this.holds.set(reservationId, bound);
      const bodyText = stringifyJsonLossless({
        reservation_id: reservationId,
        decision: 'admitted',
        state: 'HELD',
        hold_nano: bound,
        deadline,
        denied_node: null,
        denied_reason: null,
        replay: false,
        ...answer,
      });
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(bodyText);
      return;
    }

    const topUpMatch = /^\/v1\/admissions\/([^/]+)\/topups$/.exec(path);
    if (topUpMatch && req.method === 'POST') {
      const body = parseJsonLossless(raw.toString('utf8'), { allIntegersAsBigInt: true }) as Record<string, unknown>;
      this.topUps.push(body);
      const reservationId = topUpMatch[1]!;
      const amount = BigInt(String(body['amount_nano']));
      const next = (this.holds.get(reservationId) ?? 0n) + amount;
      this.holds.set(reservationId, next);
      const deadline = new Date(Date.now() + 600_000).toISOString();
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(
        stringifyJsonLossless({
          reservation_id: reservationId,
          decision: 'admitted',
          state: 'HELD',
          hold_nano: next,
          deadline,
          denied_node: null,
          denied_reason: null,
          replay: false,
        }),
      );
      return;
    }

    const extendMatch = /^\/v1\/admissions\/([^/]+)\/extend$/.exec(path);
    if (extendMatch && req.method === 'POST') {
      const body = parseJsonLossless(raw.toString('utf8'), { allIntegersAsBigInt: true }) as Record<string, unknown>;
      this.extends.push(body);
      const reservationId = extendMatch[1]!;
      const deadline = new Date(Date.now() + 600_000).toISOString();
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(
        stringifyJsonLossless({
          reservation_id: reservationId,
          decision: 'admitted',
          state: 'HELD',
          hold_nano: this.holds.get(reservationId) ?? 0n,
          deadline,
          denied_node: null,
          denied_reason: null,
          replay: false,
        }),
      );
      return;
    }

    if (path === '/v1/ingest') {
      if (this.ingestFailuresLeft > 0) {
        this.ingestFailuresLeft -= 1;
        res.writeHead(503, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ error: { code: 'unavailable', message: 'retry' } }));
        return;
      }
      const decompressed =
        req.headers['content-encoding'] === 'gzip' ? gunzipSync(raw).toString('utf8') : raw.toString('utf8');
      const batch = parseJsonLossless(decompressed) as RecordedFact[];
      this.ingestBatches.push(batch);
      const last = batch[batch.length - 1]!;
      const ack = {
        instance_id: last['instance_id'],
        local_seq: last['local_seq'],
      };
      if (this.options.lostAckOnce && !this.lostAcked) {
        this.lostAcked = true;
        res.writeHead(500, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ error: { code: 'lost_ack', message: 'ack lost after commit' } }));
        return;
      }
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(ack));
      return;
    }

    // Provider endpoints.
    const text = raw.toString('utf8');
    let parsedBody: Record<string, unknown> = {};
    if (text.length > 0) {
      try {
        parsedBody = JSON.parse(text) as Record<string, unknown>;
      } catch {
        parsedBody = {};
      }
    }
    this.providerRequests.push({
      method: req.method ?? '',
      path: req.url ?? '',
      headers: { ...req.headers },
      body: parsedBody,
      rawBody: text,
    });
    const step = this.providerQueue.shift() ?? this.options.providerDefault ?? {};
    if (step.delayMs) {
      await new Promise((resolve) => setTimeout(resolve, step.delayMs));
    }
    if (path.endsWith('/chat/completions')) {
      this.replyOpenAIChat(req, res, parsedBody, step);
    } else if (path.endsWith('/responses')) {
      this.replyOpenAIResponses(req, res, parsedBody, step);
    } else if (path.endsWith('/embeddings')) {
      this.replyOpenAIEmbeddings(req, res, parsedBody, step);
    } else if (path.endsWith('/messages')) {
      this.replyAnthropic(req, res, parsedBody, step);
    } else if (path.includes(':generateContent') || path.includes(':streamGenerateContent')) {
      this.replyGoogle(req, res, url, parsedBody, step);
    } else {
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: { message: `unknown path ${path}` } }));
    }
  }

  /** The hold of an admission: the caller's amount, or what the fake prices make of its sizes. */
  private priced(raw: string):
    | { readonly bound: bigint; readonly answer: Record<string, unknown> }
    | { readonly error: Record<string, unknown> } {
    const body = JSON.parse(raw) as Record<string, any>;
    const given = (parseJsonLossless(raw) as Record<string, unknown>)['bound_nano'];
    if (given !== undefined) return { bound: BigInt(String(given)), answer: {} };
    if (this.contracts === null) {
      return { error: { code: 'invalid_request', message: 'bound_nano: Field required' } };
    }
    const found = (body['measurements'] as Record<string, unknown>[]).map((measurement) =>
      price(body['provider'], body['api'], body['model'], measurement),
    );
    const first = found[0];
    if (first === null || first === undefined) return UNPRICED;
    if (body['require_verified'] === true) {
      return { error: { ...UNPRICED.error, reasons: first.reasons } };
    }
    const bound = found.reduce((sum, one) => sum + one!.boundNano, 0n);
    const partial = found.find((one) => one!.quality === 'partial') ?? first;
    return {
      bound,
      answer: {
        bound_nano: bound,
        bound_quality: partial.quality,
        reasons: partial.reasons,
        rates:
          body['envelope'] === true
            ? {
                prices: PRICES,
                envelope: first.envelope,
                envelope_lifetime_ms: ENVELOPE_LIFETIME_MS,
              }
            : null,
      },
    };
  }

  private usage(step: ProviderStep, request: Record<string, unknown>, protocol: string): Record<string, unknown> {
    const input = step.inputTokens ?? 20;
    const output = step.outputTokens ?? 5;
    if (step.omitUsage) {
      return protocol === 'openai-chat'
        ? { prompt_tokens: input, completion_tokens: output }
        : {};
    }
    if (protocol === 'openai-chat') {
      return {
        prompt_tokens: input,
        completion_tokens: output,
        total_tokens: input + output,
        prompt_tokens_details: { cached_tokens: 0 },
        completion_tokens_details: { reasoning_tokens: 0 },
      };
    }
    if (protocol === 'openai-responses') {
      return {
        input_tokens: input,
        output_tokens: output,
        total_tokens: input + output,
        input_tokens_details: { cached_tokens: 0 },
        output_tokens_details: { reasoning_tokens: 0 },
      };
    }
    if (protocol === 'openai-embeddings') {
      return { prompt_tokens: input, total_tokens: input };
    }
    if (protocol === 'anthropic') {
      const usage: Record<string, unknown> = {
        input_tokens: input,
        output_tokens: output,
        cache_read_input_tokens: 0,
        cache_creation_input_tokens: 0,
        service_tier: 'standard',
        speed: 'standard',
        inference_geo: 'global',
      };
      return usage;
    }
    return {
      promptTokenCount: input,
      candidatesTokenCount: output,
      totalTokenCount: input + output,
      serviceTier: 'standard',
    };
  }

  private errorBody(protocol: string, step: ProviderStep): string {
    const message = 'scripted failure';
    const type = step.errorType ?? 'api_error';
    if (protocol === 'anthropic') {
      return JSON.stringify({ type: 'error', error: { type, message } });
    }
    if (protocol === 'google') {
      return JSON.stringify({ error: { code: step.status ?? 500, message, status: type } });
    }
    return JSON.stringify({ error: { message, type, code: null } });
  }

  private replyOpenAIChat(
    req: IncomingMessage,
    res: ServerResponse,
    body: Record<string, unknown>,
    step: ProviderStep,
  ): void {
    const status = step.status ?? 200;
    if (status >= 400) {
      res.writeHead(status, { 'content-type': 'application/json', ...step.headers });
      res.end(this.errorBody('openai-chat', step));
      return;
    }
    const model = String(body['model'] ?? 'gpt-4o-mini');
    const serviceTier = step.serviceTier === undefined ? 'default' : step.serviceTier;
    if (body['stream'] === true) {
      res.writeHead(200, {
        'content-type': 'text/event-stream',
        'cache-control': 'no-cache',
        'x-request-id': 'req_stream_chat',
        ...step.headers,
      });
      const events: string[] = [];
      const base: Record<string, unknown> = {
        id: 'chatcmpl-fake',
        object: 'chat.completion.chunk',
        created: 0,
        model,
        ...(serviceTier !== null ? { service_tier: serviceTier } : {}),
      };
      events.push(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: { content: 'ok' }, finish_reason: null }], usage: null })}\n\n`);
      events.push(`data: ${JSON.stringify({ ...base, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }], usage: null })}\n\n`);
      if (!step.omitUsage) {
        events.push(
          `data: ${JSON.stringify({
            ...base,
            choices: [],
            usage: this.usage(step, body, 'openai-chat'),
          })}\n\n`,
        );
      }
      events.push('data: [DONE]\n\n');
      const eventsToSend = step.cutAfter !== undefined ? events.slice(0, step.cutAfter) : events;
      res.write(eventsToSend.join(''));
      if (step.cutAfter !== undefined) {
        setTimeout(() => res.destroy(), 30);
        return;
      }
      res.end();
      return;
    }
    const completion = {
      id: 'chatcmpl-fake',
      object: 'chat.completion',
      created: 0,
      model,
      ...(serviceTier !== null ? { service_tier: serviceTier } : {}),
      choices: [
        {
          index: 0,
          message: { role: 'assistant', content: 'ok' },
          finish_reason: 'stop',
        },
      ],
      ...(step.omitUsage ? {} : { usage: this.usage(step, body, 'openai-chat') }),
    };
    res.writeHead(200, {
      'content-type': 'application/json',
      'x-request-id': 'req_chat',
      ...step.headers,
    });
    res.end(JSON.stringify(completion));
  }

  private replyOpenAIResponses(
    req: IncomingMessage,
    res: ServerResponse,
    body: Record<string, unknown>,
    step: ProviderStep,
  ): void {
    const status = step.status ?? 200;
    if (status >= 400) {
      res.writeHead(status, { 'content-type': 'application/json', ...step.headers });
      res.end(this.errorBody('openai-responses', step));
      return;
    }
    const model = String(body['model'] ?? 'gpt-4o-mini');
    const tier = step.serviceTier === undefined ? 'default' : step.serviceTier;
    const response = {
      id: 'resp_fake',
      object: 'response',
      created_at: 0,
      model,
      status: 'completed',
      ...(tier !== null ? { service_tier: tier } : {}),
      output: [
        {
          type: 'message',
          id: 'msg_fake',
          status: 'completed',
          role: 'assistant',
          content: [{ type: 'output_text', text: 'ok', annotations: [] }],
        },
      ],
      parallel_tool_calls: true,
      tool_choice: 'auto',
      tools: [],
      ...(step.omitUsage ? {} : { usage: this.usage(step, body, 'openai-responses') }),
    };
    if (body['stream'] === true) {
      res.writeHead(200, {
        'content-type': 'text/event-stream',
        'x-request-id': 'req_stream_resp',
        ...step.headers,
      });
      const events = [
        { type: 'response.created', sequence_number: 0, response: { ...response, status: 'in_progress', usage: null } },
        { type: 'response.completed', sequence_number: 1, response },
      ];
      const serialized = events.map((event) => `event: ${String(event.type)}\ndata: ${JSON.stringify(event)}\n\n`);
      res.write(serialized.join(''));
      res.end();
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json', 'x-request-id': 'req_resp', ...step.headers });
    res.end(JSON.stringify(response));
  }

  private replyOpenAIEmbeddings(
    _req: IncomingMessage,
    res: ServerResponse,
    body: Record<string, unknown>,
    step: ProviderStep,
  ): void {
    const status = step.status ?? 200;
    if (status >= 400) {
      res.writeHead(status, { 'content-type': 'application/json', ...step.headers });
      res.end(this.errorBody('openai-embeddings', step));
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json', ...step.headers });
    res.end(
      JSON.stringify({
        object: 'list',
        data: [{ object: 'embedding', index: 0, embedding: [0.1, 0.2] }],
        model: String(body['model'] ?? 'text-embedding-3-small'),
        ...(step.omitUsage ? {} : { usage: this.usage(step, body, 'openai-embeddings') }),
      }),
    );
  }

  private replyAnthropic(
    _req: IncomingMessage,
    res: ServerResponse,
    body: Record<string, unknown>,
    step: ProviderStep,
  ): void {
    const status = step.status ?? 200;
    if (status >= 400) {
      res.writeHead(status, { 'content-type': 'application/json', 'request-id': 'req_err', ...step.headers });
      res.end(this.errorBody('anthropic', step));
      return;
    }
    const model = String(body['model'] ?? 'claude-3-5-haiku-latest');
    const usage = step.omitUsage ? undefined : this.usage(step, body, 'anthropic');
    if (body['stream'] === true) {
      res.writeHead(200, {
        'content-type': 'text/event-stream',
        'request-id': 'req_stream_msg',
        ...step.headers,
      });
      const message = {
        id: 'msg_fake',
        type: 'message',
        role: 'assistant',
        model,
        content: [],
        stop_reason: null,
        stop_sequence: null,
        usage: { input_tokens: step.inputTokens ?? 20, output_tokens: 1, service_tier: 'standard', speed: 'standard', inference_geo: 'global' },
      };
      const events: Array<[string, Record<string, unknown>]> = [
        ['message_start', { type: 'message_start', message }],
        ['content_block_start', { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } }],
        ['content_block_delta', { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: 'ok' } }],
        ['content_block_stop', { type: 'content_block_stop', index: 0 }],
        [
          'message_delta',
          {
            type: 'message_delta',
            delta: { stop_reason: 'end_turn', stop_sequence: null },
            usage: {
              output_tokens: step.outputTokens ?? 5,
              service_tier: 'standard',
              speed: 'standard',
              inference_geo: 'global',
            },
          },
        ],
        ['message_stop', { type: 'message_stop' }],
      ];
      const serialized = events
        .slice(0, step.cutAfter !== undefined ? step.cutAfter : events.length)
        .map(([name, event]) => `event: ${name}\ndata: ${JSON.stringify(event)}\n\n`);
      res.write(serialized.join(''));
      if (step.cutAfter !== undefined) {
        setTimeout(() => res.destroy(), 30);
        return;
      }
      res.end();
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json', 'request-id': 'req_msg', ...step.headers });
    res.end(
      JSON.stringify({
        id: 'msg_fake',
        type: 'message',
        role: 'assistant',
        model,
        content: [{ type: 'text', text: 'ok' }],
        stop_reason: 'end_turn',
        stop_sequence: null,
        ...(usage !== undefined ? { usage } : {}),
      }),
    );
  }

  private replyGoogle(
    _req: IncomingMessage,
    res: ServerResponse,
    url: URL,
    body: Record<string, unknown>,
    step: ProviderStep,
  ): void {
    const status = step.status ?? 200;
    if (status >= 400) {
      res.writeHead(status, { 'content-type': 'application/json', ...step.headers });
      res.end(this.errorBody('google', step));
      return;
    }
    const stream = url.pathname.includes(':streamGenerateContent');
    const modelFromPath = /\/models\/([^:]+):/.exec(url.pathname)?.[1] ?? 'gemini-2.5-flash';
    const response = {
      candidates: [
        {
          content: { role: 'model', parts: [{ text: 'ok' }] },
          finishReason: 'STOP',
          index: 0,
        },
      ],
      usageMetadata: step.omitUsage ? undefined : this.usage(step, body, 'google'),
      modelVersion: modelFromPath,
    };
    if (stream) {
      const events = step.cutAfter !== undefined ? [response].slice(0, step.cutAfter) : [
        {
          candidates: [{ content: { role: 'model', parts: [{ text: 'o' }] }, index: 0 }],
          usageMetadata: this.usage({ ...step, outputTokens: 1 }, body, 'google'),
          modelVersion: modelFromPath,
        },
        response,
      ];
      res.writeHead(200, {
        'content-type': 'text/event-stream',
        'x-request-id': 'req_stream_gemini',
        ...step.headers,
      });
      res.write(events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''));
      if (step.cutAfter !== undefined) {
        setTimeout(() => res.destroy(), 30);
        return;
      }
      res.end();
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json', 'x-request-id': 'req_gemini', ...step.headers });
    res.end(JSON.stringify(response));
  }
}
