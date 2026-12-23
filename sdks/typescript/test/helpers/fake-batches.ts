// In-memory batch APIs of OpenAI, Anthropic and Gemini, driven by their real SDKs through a
// custom `fetch`. OpenAI is at openai.fake, Anthropic at anthropic.fake, Gemini at gemini.fake. `script` maps a custom id to an ending other than success: `error`,
// `expired`, `cancelled` or `missing` (no result at all). Results come back in reverse order.

type Json = Record<string, unknown>;
interface Job {
  id: string;
  body: Json;
  requests: Json[];
}

export interface FakeBatchesOptions {
  script?: Record<string, string>;
  /** Status of the creation request. The batch exists anyway if it is 500 or higher. */
  createStatus?: number;
  connectError?: boolean;
  state?: string;
}

export class FakeBatches {
  script: Record<string, string>;
  createStatus: number;
  connectError: boolean;
  state: string;
  readonly jobs = new Map<string, Job>();
  readonly files = new Map<string, string>();
  creations = 0;
  /** (custom id, input tokens, output tokens) of every request the provider charges. */
  readonly billed: Array<[string, number, number]> = [];
  /** Called before each request is answered. */
  onRequest: ((method: string, path: string) => Promise<void> | void) | null = null;
  private counter = 0;

  constructor(options: FakeBatchesOptions = {}) {
    this.script = options.script ?? {};
    this.createStatus = options.createStatus ?? 200;
    this.connectError = options.connectError ?? false;
    this.state = options.state ?? 'running';
  }

  /** The `fetch` of all three SDKs. */
  readonly fetch = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const request = new Request(input, init);
    const url = new URL(request.url);
    const creating =
      request.method === 'POST' &&
      (url.pathname.endsWith('/batches') || url.pathname.endsWith(':batchGenerateContent'));
    if (creating && this.connectError) {
      throw Object.assign(new TypeError('fetch failed'), {
        cause: Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED' }),
      });
    }
    await this.onRequest?.(request.method, url.pathname);
    let [status, payload] = await this.reply(request, url.pathname);
    if (creating && this.createStatus !== 200) {
      [status, payload] = [this.createStatus, { error: { type: 'scripted' } }];
    }
    if (typeof payload === 'string' || payload instanceof ReadableStream) {
      return new Response(payload, { status, headers: { 'content-type': 'application/octet-stream' } });
    }
    return new Response(JSON.stringify(payload), { status, headers: { 'content-type': 'application/json' } });
  };

  /** What the output file of OpenAI job `id` is served as; tests replace it to control chunks. */
  contentOverride: ((fileId: string) => ReadableStream<Uint8Array> | null) | null = null;

  private async reply(request: Request, path: string): Promise<[number, unknown]> {
    if (path.endsWith('/files') && request.method === 'POST') {
      const form = await request.formData();
      const file = form.get('file') as File;
      const name = `file-${(this.counter += 1)}`;
      this.files.set(name, await file.text());
      return [200, { id: name, object: 'file', purpose: 'batch', bytes: file.size, created_at: 1, filename: file.name, status: 'processed' }];
    }
    if (path.endsWith('/content')) {
      const id = path.split('/').at(-2)!;
      const override = this.contentOverride?.(id);
      return [200, override ?? this.files.get(id)!];
    }
    // The hosts tell the providers apart: their paths overlap.
    const host = new URL(request.url).hostname;
    if (host === 'anthropic.fake') return this.anthropic(request, path);
    return host === 'gemini.fake' ? this.gemini(request, path) : this.openai(request, path);
  }

  private create(prefix: string, body: Json, requests: Json[]): Job {
    const job: Job = { id: `${prefix}${(this.counter += 1)}`, body, requests };
    if (this.createStatus === 200 || this.createStatus >= 500) {
      this.creations += 1;
      this.jobs.set(job.id, job);
    }
    return job;
  }

  private bill(customId: string): [number, number] {
    if (!this.billed.some(([name]) => name === customId)) this.billed.push([customId, 20, 7]);
    return [20, 7];
  }

  private job(id: string): Job {
    const job = this.jobs.get(id);
    if (job === undefined) throw new Error(`the fake has no batch ${id}`);
    return job;
  }

  // -------------------------------------------------------------------------- OpenAI
  private async openai(request: Request, path: string): Promise<[number, unknown]> {
    if (request.method === 'GET' && path.endsWith('/batches')) {
      const data = [...this.jobs.values()].map((job) => this.openaiJob(job));
      return [200, { object: 'list', data, has_more: false }];
    }
    if (request.method === 'POST' && path.endsWith('/batches')) {
      const settings = (await request.json()) as Json;
      const lines = this.files.get(String(settings['input_file_id']))!.split('\n');
      const job = this.create('batch_', settings, lines.map((line) => JSON.parse(line) as Json));
      return [200, this.openaiJob(job)];
    }
    if (path.endsWith('/cancel')) this.state = 'cancelled';
    return [200, this.openaiJob(this.job(path.replace(/\/cancel$/, '').split('/').at(-1)!))];
  }

  private openaiJob(job: Job): Json {
    const status = ({ running: 'in_progress', done: 'completed' } as Record<string, string>)[this.state] ?? this.state;
    const found: Json = {
      id: job.id,
      object: 'batch',
      endpoint: job.body['endpoint'],
      completion_window: '24h',
      created_at: 1,
      input_file_id: job.body['input_file_id'],
      metadata: job.body['metadata'] ?? null,
      status,
    };
    if (['completed', 'expired', 'cancelled'].includes(status)) {
      const [good, bad] = this.openaiResults(job);
      this.files.set(`${job.id}-out`, good);
      this.files.set(`${job.id}-err`, bad);
      found['output_file_id'] = good ? `${job.id}-out` : null;
      found['error_file_id'] = bad ? `${job.id}-err` : null;
    }
    return found;
  }

  private openaiResults(job: Job): [string, string] {
    const good: string[] = [];
    const bad: string[] = [];
    for (const request of [...job.requests].reverse()) {
      const name = String(request['custom_id']);
      const end = this.script[name] ?? 'ok';
      const row: Json = { id: 'r', custom_id: name, response: null, error: null };
      if (end === 'ok') {
        const [input, output] = this.bill(name);
        const body = {
          id: 'c',
          object: 'chat.completion',
          model: (request['body'] as Json)['model'],
          service_tier: 'default',
          usage: {
            prompt_tokens: input,
            completion_tokens: output,
            total_tokens: input + output,
            prompt_tokens_details: { cached_tokens: 0, audio_tokens: 0 },
            completion_tokens_details: { reasoning_tokens: 0, audio_tokens: 0 },
          },
        };
        row['response'] = { status_code: 200, request_id: 'q', body };
        good.push(JSON.stringify(row));
      } else if (end === 'error') {
        const error = { error: { type: 'invalid_request_error', code: null } };
        row['response'] = { status_code: 400, request_id: 'q', body: error };
        bad.push(JSON.stringify(row));
      } else if (end !== 'missing') {
        row['error'] = { code: `batch_${end}`, message: 'not executed' };
        bad.push(JSON.stringify(row));
      }
    }
    return [good.join('\n'), bad.join('\n')];
  }

  // ----------------------------------------------------------------------- Anthropic
  private async anthropic(request: Request, path: string): Promise<[number, unknown]> {
    if (request.method === 'POST' && path.endsWith('/batches')) {
      const settings = (await request.json()) as { requests: Json[] };
      return [200, this.anthropicJob(this.create('msgbatch_', {}, settings.requests))];
    }
    if (path.endsWith('/cancel')) this.state = 'cancelled';
    const parts = path.split('/');
    const job = this.job(parts[parts.indexOf('batches') + 1]!);
    if (!path.endsWith('/results')) return [200, this.anthropicJob(job)];
    const rows: string[] = [];
    for (const item of [...job.requests].reverse()) {
      const name = String(item['custom_id']);
      const end = this.script[name] ?? 'ok';
      if (end === 'missing') continue;
      let result: Json = { type: end === 'cancelled' ? 'canceled' : end };
      if (end === 'ok') {
        const [input, output] = this.bill(name);
        result = {
          type: 'succeeded',
          message: {
            id: 'msg',
            type: 'message',
            role: 'assistant',
            model: (item['params'] as Json)['model'],
            content: [{ type: 'text', text: 'ok' }],
            stop_reason: 'end_turn',
            stop_sequence: null,
            usage: {
              input_tokens: input,
              output_tokens: output,
              cache_read_input_tokens: 0,
              cache_creation_input_tokens: 0,
              service_tier: 'batch',
            },
          },
        };
      } else if (end === 'error') {
        const error = { type: 'invalid_request_error', message: 'bad' };
        result = { type: 'errored', error: { type: 'error', error } };
      }
      rows.push(JSON.stringify({ custom_id: name, result }));
    }
    return [200, rows.join('\n')];
  }

  private anthropicJob(job: Job): Json {
    const counts = ['processing', 'succeeded', 'errored', 'canceled', 'expired'];
    return {
      id: job.id,
      type: 'message_batch',
      processing_status: this.state === 'running' ? 'in_progress' : 'ended',
      request_counts: Object.fromEntries(counts.map((name) => [name, 0])),
      created_at: '2026-12-22T00:00:00Z',
      expires_at: '2026-12-23T00:00:00Z',
      ended_at: null,
      archived_at: null,
      cancel_initiated_at: null,
      results_url: `http://anthropic.fake/v1/messages/batches/${job.id}/results`,
    };
  }

  // ------------------------------------------------------------------------- Gemini
  private async gemini(request: Request, path: string): Promise<[number, unknown]> {
    if (path.endsWith(':batchGenerateContent')) {
      const settings = ((await request.json()) as { batch: Json }).batch;
      const input = settings['inputConfig'] as { requests: { requests: Json[] } };
      settings['model'] = path.split('/').at(-1)!.split(':')[0];
      return [200, this.geminiJob(this.create('batches/', settings, input.requests.requests))];
    }
    if (request.method === 'GET' && path.endsWith('/batches')) {
      return [200, { operations: [...this.jobs.values()].map((job) => this.geminiJob(job)) }];
    }
    if (path.endsWith(':cancel')) {
      this.state = 'cancelled';
      return [200, {}];
    }
    return [200, this.geminiJob(this.job(`batches/${path.split('/').at(-1)}`))];
  }

  private geminiJob(job: Job): Json {
    const state = this.state === 'done' ? 'SUCCEEDED' : this.state.toUpperCase();
    const metadata: Json = {
      displayName: job.body['displayName'],
      state: `BATCH_STATE_${state}`,
      model: `models/${String(job.body['model'])}`,
    };
    if (state === 'SUCCEEDED') {
      const rows: Json[] = [];
      for (const item of [...job.requests].reverse()) {
        const name = String((item['metadata'] as Json)['key']);
        const end = this.script[name] ?? 'ok';
        if (end === 'missing') continue;
        const row: Json = { metadata: item['metadata'] };
        if (end === 'ok') {
          const [input, output] = this.bill(name);
          row['response'] = {
            modelVersion: job.body['model'],
            candidates: [{ content: { role: 'model', parts: [{ text: 'ok' }] }, finishReason: 'STOP' }],
            usageMetadata: { promptTokenCount: input, candidatesTokenCount: output, totalTokenCount: input + output },
          };
        } else {
          row['error'] = { code: 3, message: 'bad' };
        }
        rows.push(row);
      }
      metadata['output'] = { inlinedResponses: { inlinedResponses: rows } };
    }
    return { name: job.id, metadata };
  }
}
