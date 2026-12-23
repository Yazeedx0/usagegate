import { isRecord } from './json.js';

// What admission may see of a request: sizes and price-relevant parameters, never content. The
// server computes the bound from them (contracts/conformance/measurements.json).

export const MEASUREMENT_VERSION = 1;
const MAX_MEASURED = 10 ** 12;
const MAX_CHOICES = 10 ** 6;
const MAX_NAME_LENGTH = 256;
const MAX_DEPTH = 64;
const CACHE_RETENTIONS = ['5m', '30m', '1h', '12h'] as const;
const IDENTIFIER = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/** What a request can use that no bound covers. The server refuses it if the call is strict. */
export type Feature =
  | 'multimodal_input'
  | 'server_tools'
  | 'server_context'
  | 'audio_output'
  | 'predicted_output'
  | 'reasoning_replay'
  | 'cache_pricing'
  | 'cache_storage'
  | 'opaque_input';

/** Sizes of one request, and the parameters that decide its price class. */
export interface RequestMeasurement {
  readonly provider: string;
  readonly api: string;
  readonly model: string;
  /** Provider whose request format this is (differs for compatible APIs). */
  readonly protocol: string;
  /** UTF-8 bytes of what the model reads. No tokenizer yields more tokens than bytes. */
  readonly textBytes: number;
  readonly messages: number;
  readonly tools: number;
  /** Input that is given as token ids. */
  readonly tokenIds: number;
  /** Largest output per choice, or null if the request sets none. */
  readonly outputCap: number | null;
  readonly choices: number;
  readonly reasoningDisabled: boolean;
  readonly cacheWrites: readonly string[];
  readonly requested: Readonly<Record<string, string>>;
  readonly unsupported: readonly Feature[];
}

/** The request cannot be measured, so nothing can bound its cost. */
export class RequestShapeError extends Error {
  override name = 'RequestShapeError';
}

/** A short identifier. Everything else could be content and never leaves the process. */
export function isIdentifier(value: unknown): value is string {
  return typeof value === 'string' && IDENTIFIER.test(value);
}

/** The wire form. Provider, API and model travel beside it, as in every request. */
export function measurementToJson(measured: RequestMeasurement): Record<string, unknown> {
  return {
    v: MEASUREMENT_VERSION,
    protocol: measured.protocol,
    text_bytes: measured.textBytes,
    messages: measured.messages,
    tools: measured.tools,
    token_ids: measured.tokenIds,
    output_cap: measured.outputCap,
    choices: measured.choices,
    reasoning_disabled: measured.reasoningDisabled,
    cache_writes: [...measured.cacheWrites],
    requested: { ...measured.requested },
    unsupported: [...measured.unsupported],
  };
}

type Request = Record<string, unknown>;
type Shape = Omit<RequestMeasurement, 'provider' | 'api' | 'model' | 'protocol'>;

function shape(part: Partial<Shape> & Pick<Shape, 'textBytes' | 'messages'>): Shape {
  return {
    tools: 0,
    tokenIds: 0,
    outputCap: null,
    choices: 1,
    reasoningDisabled: false,
    cacheWrites: [],
    requested: {},
    unsupported: [],
    ...part,
  };
}

/**
 * Fields of a message that hold tool arguments or results as JSON of the caller's own shape:
 * Anthropic `tool_use.input`, Gemini `functionCall.args` and `functionResponse.response`,
 * OpenAI-compatible `arguments` and `output` given as objects.
 */
const JSON_FIELDS = new Set(['input', 'args', 'response', 'arguments', 'output']);

/**
 * Measures what the model reads. No tokenizer yields more tokens than UTF-8 bytes, which is
 * what makes the count a bound.
 */
class ModelText {
  bytes = 0;
  private opaque = false;

  /** Messages: every string, number and boolean. Their own field names are framing. */
  text(...values: unknown[]): this {
    for (const value of values) this.leaves(value, 0);
    return this;
  }

  /** Schemas and arguments: names and punctuation are part of what the model reads. */
  json(...values: unknown[]): this {
    for (const value of values) {
      if (value === undefined || value === null) continue;
      this.check(value, 0);
      this.bytes += Buffer.byteLength(
        JSON.stringify(value, (_key, item: unknown) => (typeof item === 'bigint' ? String(item) : item)) ?? '',
        'utf8',
      );
    }
    return this;
  }

  get unsupported(): Feature[] {
    return this.opaque ? ['opaque_input'] : [];
  }

  /** Refuses nesting that no provider accepts, and notes what JSON would silently leave out. */
  private check(value: unknown, depth: number): void {
    if (depth > MAX_DEPTH) throw new RequestShapeError('request nesting too deep');
    if (typeof value === 'function' || typeof value === 'symbol') this.opaque = true;
    if (value !== null && typeof value === 'object') {
      for (const item of Object.values(value)) this.check(item, depth + 1);
    }
  }

  private leaves(value: unknown, depth: number): void {
    if (depth > MAX_DEPTH) throw new RequestShapeError('request nesting too deep');
    if (value === null || value === undefined) return;
    if (Array.isArray(value)) {
      for (const item of value) this.leaves(item, depth + 1);
    } else if (ArrayBuffer.isView(value)) {
      this.opaque = true;
    } else if (typeof value === 'object') {
      for (const [name, item] of Object.entries(value)) {
        if (JSON_FIELDS.has(name) && item !== null && typeof item === 'object') this.json(item);
        else this.leaves(item, depth + 1);
      }
    } else if (typeof value === 'function' || typeof value === 'symbol') {
      this.opaque = true;
    } else {
      this.bytes += Buffer.byteLength(String(value), 'utf8');
    }
  }
}

/** Every object anywhere in the structure. */
function objectsIn(
  value: unknown,
  depth = 0,
  found: Record<string, unknown>[] = [],
): Record<string, unknown>[] {
  if (depth > MAX_DEPTH) throw new RequestShapeError('request nesting too deep');
  if (value === null || typeof value !== 'object' || ArrayBuffer.isView(value)) return found;
  if (!Array.isArray(value)) found.push(value as Record<string, unknown>);
  for (const item of Object.values(value)) objectsIn(item, depth + 1, found);
  return found;
}

function anyType(value: unknown, types: ReadonlySet<string>): boolean {
  return objectsIn(value).some((item) => typeof item['type'] === 'string' && types.has(item['type']));
}

function firstOf(source: Record<string, unknown>, ...names: string[]): unknown {
  for (const name of names) {
    if (source[name] !== undefined && source[name] !== null) return source[name];
  }
  return null;
}

/** The tools of a request, or null if there are none: an empty list is not sent to the model. */
function orNull(tools: readonly unknown[]): readonly unknown[] | null {
  return tools.length > 0 ? tools : null;
}

function listOf(request: Record<string, unknown>, key: string): unknown[] {
  const value = request[key];
  if (value === null || value === undefined) return [];
  if (typeof value === 'string') return [value];
  if (!Array.isArray(value)) throw new RequestShapeError(`${key} must be a list`);
  return value;
}

function intOf(request: Record<string, unknown>, ...keys: string[]): number | null {
  for (const key of keys) {
    const value = request[key];
    if (value !== null && value !== undefined) {
      if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) {
        throw new RequestShapeError(`${key} must be a non-negative integer`);
      }
      return value;
    }
  }
  return null;
}

/** Price-relevant parameters as sent. What they lead to is decided by the server. */
function requestedOf(
  request: Request,
  fields: Readonly<Record<string, readonly string[]>>,
): Record<string, string> {
  const values: Record<string, string> = {};
  for (const [key, names] of Object.entries(fields)) {
    const value = firstOf(request, ...names);
    if (value === null) continue;
    if (!isIdentifier(value)) throw new RequestShapeError(`${key} must be a short identifier`);
    values[key] = value;
  }
  return values;
}

function typeOf(value: unknown): unknown {
  return isRecord(value) ? value['type'] : undefined;
}

/** Tools and items have a type that decides who runs and bills them. */
function hasOther(values: readonly unknown[], known: ReadonlySet<unknown>): boolean {
  return values.some((value) => isRecord(value) && !known.has(value['type'] ?? null));
}

const OPENAI_MEDIA = new Set([
  'image_url',
  'input_audio',
  'file',
  'input_image',
  'input_file',
  'computer_screenshot',
]);

function openaiCache(request: Request): { cacheWrites: string[]; unknown: Feature[] } {
  const options = request['prompt_cache_options'];
  const ttl = isRecord(options) ? options['ttl'] : null;
  if (ttl === null || ttl === undefined) return { cacheWrites: [], unknown: [] };
  if (CACHE_RETENTIONS.some((known) => known === ttl)) return { cacheWrites: [String(ttl)], unknown: [] };
  return { cacheWrites: [], unknown: ['cache_pricing'] };
}

function openaiChat(request: Request): Shape {
  const messages = listOf(request, 'messages');
  const tools = [...listOf(request, 'tools'), ...listOf(request, 'functions')];
  const modalities = request['modalities'];
  const { cacheWrites, unknown } = openaiCache(request);
  const text = new ModelText().text(messages).json(orNull(tools), request['response_format']);
  const unsupported: Feature[] = [...unknown, ...text.unsupported];
  if (anyType(messages, OPENAI_MEDIA)) unsupported.push('multimodal_input');
  if (firstOf(request, 'web_search_options') !== null) unsupported.push('server_tools');
  if (Array.isArray(modalities) && modalities.includes('audio')) unsupported.push('audio_output');
  if (firstOf(request, 'prediction') !== null) unsupported.push('predicted_output');
  return shape({
    textBytes: text.bytes,
    messages: messages.length,
    tools: tools.length,
    outputCap: intOf(request, 'max_completion_tokens', 'max_tokens'),
    choices: intOf(request, 'n') || 1,
    cacheWrites,
    requested: requestedOf(request, { service_tier: ['service_tier'] }),
    unsupported,
  });
}

/**
 * Tools that the caller executes. Every other kind runs at the provider, which bills for calls
 * and results of its own; a kind that is not known here must not pass as free.
 */
const OPENAI_OWN_TOOLS = new Set(['function', 'custom']);
const OPENAI_HIDDEN_ITEMS = new Set<unknown>(['reasoning', 'item_reference', 'compaction']);

function openaiResponses(request: Request): Shape {
  const items = listOf(request, 'input');
  const tools = listOf(request, 'tools');
  const instructions = request['instructions'];
  const { cacheWrites, unknown } = openaiCache(request);
  const text = new ModelText().text(items, instructions).json(orNull(tools), request['text']);
  const unsupported: Feature[] = [...unknown, ...text.unsupported];
  if (firstOf(request, 'previous_response_id', 'conversation', 'prompt') !== null) {
    unsupported.push('server_context');
  }
  if (anyType(items, OPENAI_MEDIA)) unsupported.push('multimodal_input');
  if (items.some((item) => OPENAI_HIDDEN_ITEMS.has(typeOf(item)))) unsupported.push('reasoning_replay');
  if (hasOther(tools, OPENAI_OWN_TOOLS)) unsupported.push('server_tools');
  return shape({
    textBytes: text.bytes,
    messages: items.length + (instructions ? 1 : 0),
    tools: tools.length,
    outputCap: intOf(request, 'max_output_tokens'),
    cacheWrites,
    requested: requestedOf(request, { service_tier: ['service_tier'] }),
    unsupported,
  });
}

function openaiEmbeddings(request: Request): Shape {
  const raw = request['input'];
  const inputs = Array.isArray(raw) ? raw : [raw];
  let textBytes = 0;
  let tokenIds = 0;
  for (const item of inputs) {
    if (typeof item === 'string') {
      textBytes += Buffer.byteLength(item, 'utf8');
    } else if (Number.isInteger(item)) {
      tokenIds += 1;
    } else if (Array.isArray(item) && item.every((value) => Number.isInteger(value))) {
      tokenIds += item.length;
    } else {
      throw new RequestShapeError('embedding input must be strings or token-id arrays');
    }
  }
  return shape({
    textBytes,
    messages: inputs.filter((item) => typeof item === 'string').length,
    tokenIds,
    outputCap: 0,
    reasoningDisabled: true,
  });
}

const ANTHROPIC_MEDIA = new Set(['image', 'document', 'redacted_thinking', 'container_upload']);
const ANTHROPIC_OWN_TOOLS = new Set([null, 'custom']);

function anthropicMessages(request: Request): Shape {
  const messages = listOf(request, 'messages');
  const system = request['system'];
  const tools = listOf(request, 'tools');
  const servers = request['mcp_servers'];
  // A summary is written by a model call of its own, with a prompt that the API adds. A
  // fallback answers with another model, at its prices.
  const summary = firstOf(request, 'compaction');
  const edits = objectsIn(request['context_management']);
  const text = new ModelText()
    .text(messages, system)
    .json(orNull(tools), request['output_config'], request['output_format'], summary);
  const unsupported: Feature[] = [...text.unsupported];
  if (anyType([messages, system], ANTHROPIC_MEDIA)) unsupported.push('multimodal_input');
  if (
    hasOther(tools, ANTHROPIC_OWN_TOOLS) ||
    (Array.isArray(servers) ? servers.length > 0 : Boolean(servers)) ||
    firstOf(request, 'container') !== null
  ) {
    unsupported.push('server_tools');
  }
  const fallbacks = firstOf(request, 'fallbacks') ?? [];
  if (
    summary !== null ||
    !Array.isArray(fallbacks) ||
    fallbacks.length > 0 ||
    edits.some((edit) => String(edit['type']).startsWith('compact'))
  ) {
    unsupported.push('server_context');
  }
  const cached = objectsIn(request).filter((item) => item['cache_control'] !== undefined);
  const forAnHour = cached.some(({ cache_control: c }) => isRecord(c) && c['ttl'] === '1h');
  return shape({
    textBytes: text.bytes,
    messages: messages.length + (system ? 1 : 0),
    tools: tools.length,
    outputCap: intOf(request, 'max_tokens'),
    cacheWrites: cached.length === 0 ? [] : forAnHour ? ['5m', '1h'] : ['5m'],
    requested: requestedOf(request, {
      service_tier: ['service_tier'],
      speed: ['speed'],
      inference_geo: ['inference_geo'],
    }),
    unsupported,
  });
}

const GEMINI_OWN_TOOLS = new Set(['function_declarations', 'functionDeclarations']);
const GEMINI_MEDIA = ['inline_data', 'inlineData', 'file_data', 'fileData'];

/** One entry of `tools` can define many functions, and each needs its own framing. */
function geminiFunctions(tool: unknown): number {
  if (!isRecord(tool)) return 1;
  let functions = 0;
  for (const name of GEMINI_OWN_TOOLS) functions += listOf(tool, name).length;
  return Math.max(1, functions);
}

function geminiGenerate(request: Request): Shape {
  const contents = listOf(request, 'contents');
  const config = firstOf(request, 'config', 'generation_config', 'generationConfig') ?? {};
  if (!isRecord(config)) throw new RequestShapeError('config must be an object');
  const own = listOf(config, 'tools');
  const tools = own.length > 0 ? own : listOf(request, 'tools');
  // The SDK has these inside config, the REST API beside generationConfig.
  const setting = (...names: string[]) => firstOf(config, ...names) || firstOf(request, ...names);
  const system = setting('system_instruction', 'systemInstruction');
  const thinking = firstOf(config, 'thinking_config', 'thinkingConfig');
  const text = new ModelText()
    .text(contents, system)
    .json(
      orNull(tools),
      firstOf(config, 'response_schema', 'responseSchema'),
      firstOf(config, 'response_json_schema', 'responseJsonSchema'),
    );
  const unsupported: Feature[] = [...text.unsupported];
  if (objectsIn(contents).some((item) => firstOf(item, ...GEMINI_MEDIA) !== null)) {
    unsupported.push('multimodal_input');
  }
  if (tools.some((tool) => isRecord(tool) && Object.keys(tool).some((k) => !GEMINI_OWN_TOOLS.has(k)))) {
    unsupported.push('server_tools');
  }
  if (setting('cached_content', 'cachedContent')) unsupported.push('cache_storage');
  const modalities = firstOf(config, 'response_modalities', 'responseModalities');
  if (listOf({ modalities }, 'modalities').some((kind) => String(kind).toUpperCase() !== 'TEXT')) {
    unsupported.push('audio_output'); // or images: neither has the price of text
  }
  if (setting('continuation_token', 'continuationToken') !== null) {
    unsupported.push('server_context');
  }
  return shape({
    textBytes: text.bytes,
    messages: contents.length + (system ? 1 : 0),
    tools: tools.reduce<number>((sum, tool) => sum + geminiFunctions(tool), 0),
    outputCap: intOf(config, 'max_output_tokens', 'maxOutputTokens'),
    choices: intOf(config, 'candidate_count', 'candidateCount') || 1,
    reasoningDisabled:
      isRecord(thinking) && firstOf(thinking, 'thinking_budget', 'thinkingBudget') === 0,
    requested: requestedOf({ ...request, ...config }, { service_tier: ['service_tier', 'serviceTier'] }),
    unsupported,
  });
}

const MEASURERS: ReadonlyMap<string, (request: Request) => Shape> = new Map([
  ['openai/chat.completions', openaiChat],
  ['openai/responses', openaiResponses],
  ['openai/embeddings', openaiEmbeddings],
  ['anthropic/messages', anthropicMessages],
  ['google/generate_content', geminiGenerate],
]);

/**
 * Measure a request without changing or keeping it. `protocol` names the provider whose API
 * `provider` reproduces (for example `openai` for a compatible endpoint).
 */
export function measureRequest(
  provider: string,
  api: string,
  request: Record<string, unknown>,
  protocol: string | null = null,
): RequestMeasurement {
  const format = MEASURERS.has(`${provider}/${api}`) ? provider : (protocol ?? provider);
  const measurer = MEASURERS.get(`${format}/${api}`);
  if (measurer === undefined) throw new RequestShapeError(`cannot measure ${provider}/${api} requests`);
  const model = request['model'];
  if (typeof model !== 'string' || model.length === 0) {
    throw new RequestShapeError('request has no model');
  }
  if ([...model].length > MAX_NAME_LENGTH) throw new RequestShapeError('the model name is too long');
  const found = measurer(request);
  const sizes = [found.textBytes, found.messages, found.tools, found.tokenIds, found.outputCap ?? 0];
  if (sizes.some((size) => size > MAX_MEASURED) || found.choices > MAX_CHOICES) {
    throw new RequestShapeError('the request is too large to be measured');
  }
  return {
    ...found,
    provider,
    api,
    model,
    protocol: format,
    cacheWrites: CACHE_RETENTIONS.filter((known) => found.cacheWrites.includes(known)),
    unsupported: [...new Set(found.unsupported)].sort(),
  };
}
