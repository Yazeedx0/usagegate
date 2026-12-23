import { UsageError } from './errors.js';
import { isRecord, plainValue } from './json.js';
import { label } from './report.js';

// How each provider's batch API is driven through its official SDK. A driver only makes
// requests and reads answers; admission and accounting are in batches.ts.
//
// Sources (read 2026-12-22):
//   OpenAI     developers.openai.com/api/docs/guides/batch
//   Anthropic  platform.claude.com/docs/en/build-with-claude/batch-processing
//   Gemini     ai.google.dev/gemini-api/docs/batch-api

export type BatchStatus = 'running' | 'cancelling' | 'ended';
export type BatchRequest = readonly [customId: string, request: Record<string, unknown>];

/** Metadata field with the id of our ticket, which finds a batch whose creation was not answered. */
export const KEY = 'usagegate_batch';

export interface Job {
  readonly id: string;
  readonly status: BatchStatus;
  readonly raw: unknown;
  /** The provider refused the whole batch before it processed any request. */
  readonly nothingRan: boolean;
}

export interface ItemResult {
  readonly customId: string;
  /** The provider's native response, if the request succeeded. */
  readonly response?: unknown;
  readonly error?: unknown;
  readonly errorType: string | null;
  readonly httpStatus: number | null;
  /** The provider reports an end for which it documents that the request is not charged. */
  readonly unbilled: boolean;
}

export interface BatchDriver {
  readonly apis: readonly string[];
  /** Refuses a client or a request that cannot be submitted, before anything is reserved. */
  check(sdk: unknown, items: readonly BatchRequest[]): void;
  /** Free preparation; repeating it has no cost. Its result is passed to `create`. */
  upload(sdk: unknown, key: string, api: string, items: readonly BatchRequest[]): Promise<unknown>;
  /** Exactly one request: a batch must never be submitted twice. */
  create(
    sdk: unknown,
    key: string,
    api: string,
    prepared: unknown,
    options: Readonly<Record<string, unknown>>,
  ): Promise<Job>;
  get(sdk: unknown, batchId: string): Promise<Job>;
  cancel(sdk: unknown, batchId: string): Promise<Job>;
  /** The id of the batch created for `key`, or null if the provider cannot tell. */
  find(sdk: unknown, key: string): Promise<string | null>;
  results(sdk: unknown, job: Job): AsyncGenerator<ItemResult, void, undefined>;
}

/** The SDK client as far as a driver uses it, checked once so that a wrong client fails early. */
function shaped<T>(sdk: unknown, label: string, paths: readonly string[]): T {
  for (const path of paths) {
    let node: unknown = sdk;
    for (const name of path.split('.')) {
      node = node !== null && typeof node === 'object' ? (node as Record<string, unknown>)[name] : undefined;
    }
    if (typeof node !== 'function') {
      throw new UsageError(`${label} batches need an official SDK client with ${path}()`);
    }
  }
  return sdk as T;
}

function field(source: unknown, name: string): unknown {
  return isRecord(source) ? source[name] : undefined;
}

function text(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

// ------------------------------------------------------------------------------ OpenAI
const ENDPOINTS: Readonly<Record<string, string>> = {
  'chat.completions': '/v1/chat/completions',
  responses: '/v1/responses',
  embeddings: '/v1/embeddings',
};
const FIND_LIMIT = 100;
// "You will be charged for tokens consumed from any completed requests": requests that did not
// finish before the batch expired or was cancelled get one of these codes instead.
const OPENAI_UNBILLED: ReadonlySet<string> = new Set(['batch_expired', 'batch_cancelled']);

interface OpenAIBatch {
  readonly id: string;
  readonly status: string;
  readonly output_file_id?: string | null;
  readonly error_file_id?: string | null;
  readonly metadata?: Record<string, string> | null;
}

interface OpenAISdk {
  withOptions(options: { maxRetries: number }): OpenAISdk;
  files: {
    create(body: { file: File; purpose: 'batch' }): Promise<{ id: string }>;
    content(fileId: string): Promise<Response>;
  };
  batches: {
    create(body: Record<string, unknown>): Promise<OpenAIBatch>;
    retrieve(batchId: string): Promise<OpenAIBatch>;
    cancel(batchId: string): Promise<OpenAIBatch>;
    list(query: { limit: number }): Promise<{ data: OpenAIBatch[] }>;
  };
}

const OPENAI_METHODS = [
  'withOptions',
  'files.create',
  'files.content',
  'batches.create',
  'batches.retrieve',
  'batches.cancel',
  'batches.list',
];

function openaiJob(batch: OpenAIBatch): Job {
  const ended = ['completed', 'failed', 'expired', 'cancelled'].includes(batch.status);
  const status: BatchStatus =
    batch.status === 'cancelling' ? 'cancelling' : ended ? 'ended' : 'running';
  // "failed" means that the input file did not pass validation.
  const refused = batch.status === 'failed' && !(batch.output_file_id || batch.error_file_id);
  return { id: batch.id, status, raw: batch, nothingRan: refused };
}

function openaiRead(line: string): ItemResult {
  const row = JSON.parse(line) as Record<string, unknown>;
  const customId = String(row['custom_id']);
  const response = isRecord(row['response']) ? row['response'] : null;
  const error = row['error'];
  const status = typeof response?.['status_code'] === 'number' ? response['status_code'] : null;
  const body = response?.['body'];
  const failed = isRecord(error) && Object.keys(error).length > 0;
  if (status === 200 && !failed) {
    return { customId, response: body, errorType: null, httpStatus: status, unbilled: false };
  }
  const found = failed ? error : isRecord(field(body, 'error')) ? field(body, 'error') : {};
  const code = text(field(found, 'code')) ?? text(field(found, 'type'));
  return {
    customId,
    error: found,
    errorType: label(code),
    httpStatus: status,
    unbilled: response === null && code !== null && OPENAI_UNBILLED.has(code),
  };
}

const openai: BatchDriver = {
  apis: Object.keys(ENDPOINTS),

  check(sdk) {
    shaped<OpenAISdk>(sdk, 'OpenAI', OPENAI_METHODS);
  },

  async upload(sdk, key, api, items) {
    const lines = items.map(([customId, request]) =>
      JSON.stringify({
        custom_id: customId,
        method: 'POST',
        url: ENDPOINTS[api],
        body: plainValue(request),
      }),
    );
    const file = new File([lines.join('\n')], `${key}.jsonl`, { type: 'application/jsonl' });
    return (await shaped<OpenAISdk>(sdk, 'OpenAI', OPENAI_METHODS).files.create({ file, purpose: 'batch' })).id;
  },

  async create(sdk, key, api, prepared, options) {
    const { metadata, ...settings } = options;
    const once = shaped<OpenAISdk>(sdk, 'OpenAI', OPENAI_METHODS).withOptions({ maxRetries: 0 });
    return openaiJob(
      await once.batches.create({
        completion_window: '24h',
        ...settings,
        input_file_id: prepared,
        endpoint: ENDPOINTS[api],
        metadata: { ...(isRecord(metadata) ? metadata : {}), [KEY]: key },
      }),
    );
  },

  async get(sdk, batchId) {
    return openaiJob(await shaped<OpenAISdk>(sdk, 'OpenAI', OPENAI_METHODS).batches.retrieve(batchId));
  },

  async cancel(sdk, batchId) {
    return openaiJob(await shaped<OpenAISdk>(sdk, 'OpenAI', OPENAI_METHODS).batches.cancel(batchId));
  },

  async find(sdk, key) {
    const page = await shaped<OpenAISdk>(sdk, 'OpenAI', OPENAI_METHODS).batches.list({ limit: FIND_LIMIT });
    return page.data.find((batch) => batch.metadata?.[KEY] === key)?.id ?? null;
  },

  async *results(sdk, job) {
    const batch = job.raw as OpenAIBatch;
    const client = shaped<OpenAISdk>(sdk, 'OpenAI', OPENAI_METHODS);
    for (const fileId of [batch.output_file_id, batch.error_file_id]) {
      if (!fileId) continue;
      const body = (await client.files.content(fileId)).body;
      if (body === null) continue;
      // A result file has one line per request and can be large: read it as it arrives.
      const reader = body.getReader();
      const decoder = new TextDecoder();
      let pending = '';
      try {
        for (;;) {
          const chunk = await reader.read();
          if (chunk.done) break;
          pending += decoder.decode(chunk.value, { stream: true });
          let start = 0;
          for (let end = pending.indexOf('\n'); end >= 0; end = pending.indexOf('\n', start)) {
            const line = pending.slice(start, end);
            start = end + 1;
            if (line.trim()) yield openaiRead(line);
          }
          pending = pending.slice(start);
        }
        pending += decoder.decode();
        if (pending.trim()) yield openaiRead(pending);
      } finally {
        await reader.cancel().catch(() => undefined);
      }
    }
  },
};

// --------------------------------------------------------------------------- Anthropic
// "You aren't billed for these requests" is stated for each of these result types.
const ANTHROPIC_UNBILLED: ReadonlySet<string> = new Set(['errored', 'canceled', 'expired']);

interface AnthropicBatch {
  readonly id: string;
  readonly processing_status: string;
}

interface AnthropicRow {
  readonly custom_id: string;
  readonly result: { readonly type: string; readonly message?: unknown; readonly error?: unknown };
}

interface AnthropicSdk {
  withOptions(options: { maxRetries: number }): AnthropicSdk;
  messages: {
    batches: {
      create(body: Record<string, unknown>): Promise<AnthropicBatch>;
      retrieve(batchId: string): Promise<AnthropicBatch>;
      cancel(batchId: string): Promise<AnthropicBatch>;
      results(batchId: string): Promise<AsyncIterable<AnthropicRow>>;
    };
  };
}

const ANTHROPIC_METHODS = [
  'withOptions',
  'messages.batches.create',
  'messages.batches.retrieve',
  'messages.batches.cancel',
  'messages.batches.results',
];

function anthropicJob(batch: AnthropicBatch): Job {
  const status: BatchStatus =
    batch.processing_status === 'ended'
      ? 'ended'
      : batch.processing_status === 'canceling'
        ? 'cancelling'
        : 'running';
  return { id: batch.id, status, raw: batch, nothingRan: false };
}

function anthropicRead(row: AnthropicRow): ItemResult {
  const { result } = row;
  if (result.type === 'succeeded') {
    return { customId: row.custom_id, response: result.message, errorType: null, httpStatus: null, unbilled: false };
  }
  const error = field(field(result, 'error'), 'error');
  const kind = text(field(error, 'type'));
  return {
    customId: row.custom_id,
    error,
    errorType: kind ? `${result.type}:${label(kind)}` : String(result.type),
    httpStatus: null,
    unbilled: ANTHROPIC_UNBILLED.has(result.type),
  };
}

const anthropic: BatchDriver = {
  apis: ['messages'],

  check(sdk) {
    shaped<AnthropicSdk>(sdk, 'Anthropic', ANTHROPIC_METHODS);
  },

  async upload(_sdk, _key, _api, items) {
    return items.map(([customId, request]) => ({ custom_id: customId, params: { ...request } }));
  },

  async create(sdk, _key, _api, prepared, options) {
    const once = shaped<AnthropicSdk>(sdk, 'Anthropic', ANTHROPIC_METHODS).withOptions({ maxRetries: 0 });
    return anthropicJob(await once.messages.batches.create({ ...options, requests: prepared }));
  },

  async get(sdk, batchId) {
    return anthropicJob(
      await shaped<AnthropicSdk>(sdk, 'Anthropic', ANTHROPIC_METHODS).messages.batches.retrieve(batchId),
    );
  },

  async cancel(sdk, batchId) {
    return anthropicJob(
      await shaped<AnthropicSdk>(sdk, 'Anthropic', ANTHROPIC_METHODS).messages.batches.cancel(batchId),
    );
  },

  /** Message Batches carry no metadata, so nothing links one to our ticket. */
  async find() {
    return null;
  },

  async *results(sdk, job) {
    const rows = await shaped<AnthropicSdk>(sdk, 'Anthropic', ANTHROPIC_METHODS).messages.batches.results(job.id);
    for await (const row of rows) yield anthropicRead(row);
  },
};

// ------------------------------------------------------------------------------ Gemini
const GEMINI_ENDED: ReadonlySet<string> = new Set([
  'SUCCEEDED',
  'PARTIALLY_SUCCEEDED',
  'FAILED',
  'CANCELLED',
  'EXPIRED',
]);
const GEMINI_KEY = 'key';

interface GeminiBatch {
  readonly name?: string;
  readonly displayName?: string;
  readonly state?: string;
  readonly dest?: { readonly inlinedResponses?: readonly GeminiRow[] };
}

interface GeminiRow {
  readonly response?: unknown;
  readonly metadata?: Record<string, string>;
  readonly error?: { readonly code?: number };
}

interface GeminiSdk {
  vertexai?: boolean;
  batches: {
    create(params: Record<string, unknown>): Promise<GeminiBatch>;
    get(params: { name: string }): Promise<GeminiBatch>;
    cancel(params: { name: string }): Promise<void>;
    list(params: { config: { pageSize: number } }): Promise<{ page: GeminiBatch[] }>;
  };
}

const GEMINI_METHODS = ['batches.create', 'batches.get', 'batches.cancel', 'batches.list'];

function geminiJob(batch: GeminiBatch): Job {
  const state = String(batch.state ?? '').replace(/^(JOB|BATCH)_STATE_/, '');
  const status: BatchStatus =
    state === 'CANCELLING' ? 'cancelling' : GEMINI_ENDED.has(state) ? 'ended' : 'running';
  return { id: String(batch.name), status, raw: batch, nothingRan: false };
}

/**
 * Gemini Developer API batches with inline requests (at most 20 MB for the whole batch). The
 * documentation does not say whether requests of a failed, cancelled or expired job are
 * charged, so requests without a result stay uncertain.
 */
const google: BatchDriver = {
  apis: ['generate_content'],

  check(sdk, items) {
    const client = shaped<GeminiSdk>(sdk, 'Gemini', GEMINI_METHODS);
    if (client.vertexai === true) {
      throw new UsageError(
        'Vertex AI batches read and write Cloud Storage or BigQuery and are not supported by ' +
          'submitBatch; use the Gemini Developer API',
      );
    }
    if (new Set(items.map(([, request]) => String(request['model']))).size !== 1) {
      throw new UsageError('all requests of a Gemini batch need the same model');
    }
    for (const [, request] of items) {
      const unknown = Object.keys(request).filter((name) => !['model', 'contents', 'config'].includes(name));
      if (unknown.length > 0) {
        throw new UsageError(`unknown Gemini request fields: ${unknown.sort().join(', ')}`);
      }
    }
  },

  async upload(_sdk, _key, _api, items) {
    const requests = items.map(([customId, request]) => ({
      contents: request['contents'],
      config: request['config'],
      metadata: { [GEMINI_KEY]: customId },
    }));
    return { model: String(items[0]![1]['model']), requests };
  },

  async create(sdk, key, _api, prepared, options) {
    const { model, requests } = prepared as { model: string; requests: unknown[] };
    const http = isRecord(options['httpOptions']) ? options['httpOptions'] : {};
    const config = { ...options, displayName: key, httpOptions: { ...http, retryOptions: { attempts: 1 } } };
    return geminiJob(await shaped<GeminiSdk>(sdk, 'Gemini', GEMINI_METHODS).batches.create({ model, src: requests, config }));
  },

  async get(sdk, batchId) {
    return geminiJob(await shaped<GeminiSdk>(sdk, 'Gemini', GEMINI_METHODS).batches.get({ name: batchId }));
  },

  async cancel(sdk, batchId) {
    await shaped<GeminiSdk>(sdk, 'Gemini', GEMINI_METHODS).batches.cancel({ name: batchId });
    return google.get(sdk, batchId);
  },

  async find(sdk, key) {
    const page = await shaped<GeminiSdk>(sdk, 'Gemini', GEMINI_METHODS).batches.list({
      config: { pageSize: FIND_LIMIT },
    });
    return page.page.find((batch) => batch.displayName === key)?.name ?? null;
  },

  async *results(_sdk, job) {
    for (const row of (job.raw as GeminiBatch).dest?.inlinedResponses ?? []) {
      yield {
        customId: row.metadata?.[GEMINI_KEY] ?? '',
        response: row.response,
        error: row.error,
        errorType: row.error === undefined ? null : `status_${String(row.error.code)}`,
        httpStatus: null,
        unbilled: false,
      };
    }
  },
};

/** By provider, not by protocol: another provider's batch API needs its own verification. */
export const DRIVERS: Readonly<Record<string, BatchDriver>> = { openai, anthropic, google };

export function driverFor(provider: string): BatchDriver {
  const driver = Object.hasOwn(DRIVERS, provider) ? DRIVERS[provider] : undefined;
  if (driver === undefined) {
    throw new UsageError(
      `batches of ${JSON.stringify(provider)} are not supported (supported: ${Object.keys(DRIVERS).join(', ')})`,
    );
  }
  return driver;
}
