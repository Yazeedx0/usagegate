import type { UsageGateClient } from './client.js';
import { Bound } from './contracts.js';
import { isExternallyMetered, runWithExternalMetering } from './context.js';
import { UsageError } from './errors.js';
import { isRecord } from './json.js';
import { AiSdkReporter, type UsageReport } from './report.js';
import type { Reservation } from './reservation.js';
import { NO_RETRY } from './retry.js';

export interface VercelModelLike {
  readonly provider: string;
  readonly modelId: string;
}

export interface VercelCallOptionsLike {
  readonly prompt?: readonly unknown[];
  readonly maxOutputTokens?: number;
  readonly tools?: readonly unknown[];
  readonly abortSignal?: AbortSignal;
  readonly providerOptions?: Readonly<Record<string, unknown>>;
  readonly headers?: Readonly<Record<string, string | undefined>>;
  readonly [key: string]: unknown;
}

export interface VercelMiddlewareOptions {
  /** Override the UsageGate provider id when the AI SDK provider name differs. */
  readonly provider?: string;
  /** Override the UsageGate API id (chat.completions, responses, messages, generate_content). */
  readonly api?: string;
  readonly tags?: Readonly<Record<string, string>>;
  readonly customer?: string;
  readonly bound?: Bound;
  readonly strict?: boolean;
  readonly onWarning?: (message: string) => void;
}

export interface VercelGenerateOptions<R> {
  readonly doGenerate: () => PromiseLike<R>;
  readonly doStream: () => PromiseLike<unknown>;
  readonly params: VercelCallOptionsLike;
  readonly model: VercelModelLike;
}

export interface VercelStreamResultLike {
  readonly stream: ReadableStream<unknown>;
  readonly [key: string]: unknown;
}

export interface VercelStreamOptions<R> {
  readonly doGenerate: () => PromiseLike<unknown>;
  readonly doStream: () => PromiseLike<R>;
  readonly params: VercelCallOptionsLike;
  readonly model: VercelModelLike;
}

export const VERCEL_MIDDLEWARE_SPECIFICATION_VERSION = 'v4';

interface ProviderMapping {
  readonly provider: string;
  readonly api: string;
}

export function mapVercelModel(
  model: VercelModelLike,
  options: VercelMiddlewareOptions = {},
): ProviderMapping {
  if (options.provider !== undefined && options.api !== undefined) {
    return { provider: options.provider, api: options.api };
  }
  const rawProvider = model.provider.toLowerCase();
  let provider: string;
  let api: string;
  if (rawProvider.startsWith('openai')) {
    provider = 'openai';
    api = rawProvider.includes('response') ? 'responses' : 'chat.completions';
  } else if (rawProvider.startsWith('anthropic')) {
    provider = 'anthropic';
    api = 'messages';
  } else if (rawProvider.startsWith('google')) {
    provider = 'google';
    api = 'generate_content';
  } else {
    throw new UsageError(
      `Vercel AI SDK model provider ${JSON.stringify(model.provider)} is not mapped to a ` +
        'UsageGate provider endpoint; pass { provider, api } explicitly to usagegateMiddleware()',
    );
  }
  return {
    provider: options.provider ?? provider,
    api: options.api ?? api,
  };
}

type Request = Record<string, unknown>;

// What `ug.quote` measures. A provider package of the AI SDK builds the real request below this
// middleware, so this one has the same sizes and price-relevant parameters, not the same layout.

/** What stands for an image, audio or document in each API: no size bounds its tokens. */
const MEDIA: ReadonlyMap<string, unknown> = new Map<string, unknown>([
  ['chat.completions', { type: 'image_url' }],
  ['responses', { type: 'input_image' }],
  ['messages', { type: 'image' }],
  ['generate_content', { inlineData: {} }],
]);

function isMedia(part: unknown): boolean {
  if (!isRecord(part)) return false;
  // Tool results may hold files as well.
  const output = part['output'];
  const value = isRecord(output) && output['type'] === 'content' ? output['value'] : null;
  if (Array.isArray(value)) return value.some((item) => !isRecord(item) || item['type'] !== 'text');
  return ['file', 'reasoning-file', 'image'].includes(String(part['type']));
}

/** Parts whose real input tokens the provider hides, because it keeps or encrypts them. */
function hiddenItem(api: string, part: unknown): Request | null {
  if (!isRecord(part)) return null;
  if (api === 'responses') {
    if (part['type'] === 'reasoning') return { type: 'reasoning' };
    if (part['type'] === 'custom') return { type: 'compaction' };
  }
  const redacted = [...providerEntries(part)].some((entry) => entry['redactedData'] !== undefined);
  return api === 'messages' && redacted ? { type: 'redacted_thinking' } : null;
}

/** The options for each provider, whatever name its package uses. */
function* providerEntries(holder: Request): Generator<Request> {
  const options = holder['providerOptions'];
  if (!isRecord(options)) return;
  for (const entry of Object.values(options)) if (isRecord(entry)) yield entry;
}

/** Every cache setting in the call. One that is not sent only raises the bound. */
function cacheControls(value: unknown, depth = 0): unknown[] {
  if (value === null || typeof value !== 'object' || ArrayBuffer.isView(value) || depth > 32) return [];
  const { cacheControl, cache_control: snake } = value as Request;
  const own = cacheControl ?? snake;
  return [
    ...(own === undefined || own === null ? [] : [own]),
    ...Object.values(value).flatMap((item) => cacheControls(item, depth + 1)),
  ];
}

/** Options that decide the price class or add input. The rest is of no interest to a bound. */
const PRICE_OPTIONS = new Set([
  'service_tier',
  'speed',
  'inference_geo',
  'max_completion_tokens',
  'prompt_cache_options',
  'prediction',
  'previous_response_id',
  'conversation',
  'container',
  'mcp_servers',
  'context_management',
  'compaction',
  'fallbacks',
  'modalities',
  'cached_content',
  'continuation_token',
  'thinking_config',
  'response_modalities',
]);

function priceOptions(params: VercelCallOptionsLike): Request {
  const found: Request = {};
  for (const entry of providerEntries(params)) {
    for (const [name, value] of Object.entries(entry)) {
      const snake = name.replace(/[A-Z]/g, (letter) => `_${letter.toLowerCase()}`);
      if (PRICE_OPTIONS.has(snake)) found[snake] = value;
      if (snake === 'shared_request_type') found['service_tier'] = value; // Vertex AI
    }
  }
  return found;
}

function functionTool(api: string, tool: Request): Request {
  const { name, description, inputSchema, parameters, inputExamples } = tool;
  const schema = inputSchema ?? parameters ?? {};
  const defined = { name, description, input_examples: inputExamples };
  if (api === 'messages') return { ...defined, input_schema: schema };
  if (api === 'generate_content') {
    return { functionDeclarations: [{ ...defined, parameters: schema }] };
  }
  return { type: 'function', function: { ...defined, parameters: schema } };
}

/** A tool of the provider, such as `openai.web_search`: it may bill for calls and results. */
function providerTool(api: string, tool: Request): Request {
  const id = String(tool['id'] ?? tool['name'] ?? UNKNOWN_TOOL);
  const kind = id.slice(id.indexOf('.') + 1);
  return api === 'generate_content' ? { [kind]: tool['args'] ?? {} } : { type: kind, args: tool['args'] };
}

const UNKNOWN_TOOL = 'unknown';

/**
 * The Anthropic package adds the thinking budget to the output cap. A budget that it derives
 * from the `reasoning` setting is not known here, and then only the context window is a bound.
 */
function anthropicCap(params: VercelCallOptionsLike): number | undefined {
  const { maxOutputTokens: cap, reasoning } = params;
  const thinking = [...providerEntries(params)].map((entry) => entry['thinking']).find(isRecord);
  if (cap === undefined) return undefined;
  if (thinking === undefined) {
    const derived = ![undefined, null, 'none', 'provider-default'].includes(reasoning as string);
    return derived ? undefined : cap;
  }
  if (thinking['type'] !== 'enabled') return cap;
  const budget = thinking['budgetTokens'] ?? 1024; // what the package sends without one
  return typeof budget === 'number' ? cap + budget : undefined;
}

function measurableRequest(
  api: string,
  model: VercelModelLike,
  params: VercelCallOptionsLike,
): Request {
  const system: unknown[] = [];
  const messages: unknown[] = [];
  for (const message of params.prompt ?? []) {
    const { role, content } = isRecord(message) ? message : { role: 'user', content: message };
    const parts = Array.isArray(content) ? content : [content];
    const hidden = parts.map((part) => hiddenItem(api, part)).filter((item) => item !== null);
    const shown = parts.map((part) => (isMedia(part) ? MEDIA.get(api) : part));
    if (role === 'system') system.push(...shown);
    else messages.push({ role, content: [...shown, ...(api === 'responses' ? [] : hidden)] });
    if (api === 'responses') messages.push(...hidden);
  }
  const given = (params.tools ?? []).filter(isRecord);
  const own = given.filter((tool) => tool['type'] === 'function' || tool['type'] === undefined);
  const foreign = given.filter((tool) => !own.includes(tool));
  const tools = [
    ...own.map((tool) => functionTool(api, tool)),
    ...foreign.map((tool) => providerTool(api, tool)),
  ];
  const format = params['responseFormat'];
  const schema = isRecord(format) && format['type'] === 'json' ? format : null;
  const options = priceOptions(params);
  const base = { ...options, model: model.modelId, tools };
  const instructions = system.length > 0 ? { role: 'system', content: system } : null;
  const all = instructions === null ? messages : [instructions, ...messages];
  switch (api) {
    case 'responses':
      return { ...base, input: all, text: schema, max_output_tokens: params.maxOutputTokens };
    case 'messages':
      return {
        ...base,
        system: instructions === null ? undefined : system,
        messages,
        // Models without structured output get the schema as one more tool.
        tools: schema === null ? tools : [...tools, { name: 'json', input_schema: schema }],
        max_tokens: anthropicCap(params),
        cache: cacheControls([params.prompt, params.tools, params.providerOptions]).map((control) => ({
          cache_control: control,
        })),
      };
    case 'generate_content':
      return {
        model: model.modelId,
        contents: messages,
        config: {
          ...options,
          systemInstruction: instructions === null ? undefined : system,
          tools,
          responseJsonSchema: schema,
          maxOutputTokens: params.maxOutputTokens,
        },
      };
    default:
      return {
        ...base,
        messages: all,
        response_format: schema,
        max_tokens: params.maxOutputTokens,
        ...(foreign.length > 0 ? { web_search_options: {} } : {}),
      };
  }
}

function responseId(result: unknown): string | null {
  const response = isRecord(result) ? result['response'] : null;
  const id = isRecord(response) ? response['id'] : null;
  return typeof id === 'string' && id.length > 0 ? id : null;
}

async function settleSafely(
  ug: UsageGateClient,
  reservation: Reservation,
  usage: UsageReport,
  providerRequestId: string | null,
): Promise<void> {
  try {
    await reservation.settle(usage, { providerRequestId });
  } catch (error) {
    ug.reportError(error instanceof Error ? error : new Error(String(error)));
  }
}

/**
 * UsageGate middleware for the Vercel AI SDK (`wrapLanguageModel`).
 *
 * AI SDK retries are executed above the middleware and invoke the wrapped model again, so
 * every retry is observed as its own admission and durable attempt. Provider-internal hidden
 * retries below the middleware are not observable; disable them in the provider configuration.
 */
export function usagegateMiddleware(ug: UsageGateClient, options: VercelMiddlewareOptions = {}) {
  /** Admit one call of the wrapped model and run it. */
  const guard = async <R>(
    model: VercelModelLike,
    params: VercelCallOptionsLike,
    call: () => PromiseLike<R>,
  ): Promise<{ result: R; reservation: Reservation; reporter: AiSdkReporter }> => {
    const { provider, api } = mapVercelModel(model, options);
    ug.requireDurableIfStrict(options.strict);
    const bound =
      options.bound ??
      ug.quote(provider, api, measurableRequest(api, model, params), { strict: options.strict });
    const reservation = ug.reserve(bound, {
      ...(options.tags !== undefined ? { tags: options.tags } : {}),
      ...(options.customer !== undefined ? { customer: options.customer } : {}),
    });
    const ignored = ug.capability(provider, api).ignoredUsageCounters;
    const reporter = new AiSdkReporter(api, { provider, ignored }, params.tools);
    try {
      const result = await reservation.run(
        () => Promise.resolve(runWithExternalMetering(() => call())),
        { profile: NO_RETRY, maxRetries: 0, signal: params.abortSignal },
      );
      return { result, reservation, reporter };
    } catch (error) {
      await reservation.close().catch(() => undefined);
      throw error;
    }
  };

  return {
    specificationVersion: VERCEL_MIDDLEWARE_SPECIFICATION_VERSION,
    async wrapGenerate<R>({ doGenerate, params, model }: VercelGenerateOptions<R>): Promise<R> {
      if (isExternallyMetered()) return await doGenerate();
      const { result, reservation, reporter } = await guard(model, params, doGenerate);
      await settleSafely(ug, reservation, reporter.respond(result), responseId(result));
      return result;
    },
    async wrapStream<R extends VercelStreamResultLike>({
      doStream,
      params,
      model,
    }: VercelStreamOptions<R>): Promise<R> {
      if (isExternallyMetered()) return await doStream();
      const { result, reservation, reporter } = await guard(model, params, doStream);
      const reader = result.stream.getReader();
      let id = responseId(result);
      let settled = false;
      const settle = async (interrupted: boolean): Promise<void> => {
        if (settled) return;
        settled = true;
        await settleSafely(ug, reservation, reporter.report(interrupted), id);
      };
      const wrapped = new ReadableStream<unknown>({
        async pull(controller) {
          try {
            const { done, value } = await reader.read();
            if (done) {
              await settle(false);
              controller.close();
              return;
            }
            // A part that arrives after a cancellation is not accounted for any more.
            if (!settled) reporter.feed(value);
            if (isRecord(value) && value['type'] === 'response-metadata') {
              id ??= responseId({ response: value });
            }
            controller.enqueue(value);
          } catch (error) {
            await settle(true);
            controller.error(error);
          }
        },
        async cancel(reason) {
          await settle(true);
          try {
            await reader.cancel(reason);
          } catch {
            // ignore cancellation failure
          }
        },
      });
      return { ...result, stream: wrapped } as R;
    },
  };
}

export default usagegateMiddleware;
