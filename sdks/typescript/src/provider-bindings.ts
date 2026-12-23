import type { UsageGateClient, ReserveOptions } from './client.js';
import { Bound } from './contracts.js';
import { isExternallyMetered } from './context.js';
import { UsageError } from './errors.js';
import { inspectException, NonBillableRegistry } from './outcomes.js';
import {
  ANTHROPIC_RETRY,
  GenaiProfile,
  NO_RETRY,
  OPENAI_RETRY,
  type RetryProfile,
} from './retry.js';
import { isRecord, plainValue } from './json.js';
import { usageReporter, type UsageReport, type UsageReporter } from './report.js';
import { Reservation, Attempt } from './reservation.js';

export interface Endpoint {
  readonly provider: string;
  readonly api: string;
  readonly protocol: string;
  readonly ignored: readonly string[];
}

export interface GuardedCallOptions extends ReserveOptions {
  readonly bound?: Bound;
  readonly strict?: boolean;
  readonly requestOptions?: Record<string, unknown>;
  readonly retryProfile?: RetryProfile;
  readonly maxRetries?: number;
  readonly sample?: () => number;
  readonly onWarning?: (message: string) => void;
}

interface ProviderProfileResult {
  readonly profile: RetryProfile;
  readonly maxRetries: number;
}

type Method = (...args: unknown[]) => unknown;

interface Binding {
  readonly protocol: string;
  readonly api: string;
  readonly method: string;
  readonly streamMethod?: string;
  readonly streams: boolean;
  readonly profile: (client: unknown, params: Record<string, unknown>) => ProviderProfileResult;
  readonly shape: (params: Record<string, unknown>) => Record<string, unknown>;
  readonly prepare: (params: Record<string, unknown>, options: {
    readonly stream: boolean;
    readonly retryCount: number;
    readonly signal?: AbortSignal;
    readonly requestOptions?: Record<string, unknown>;
    readonly onWarning?: (message: string) => void;
  }) => { readonly callParams: unknown; readonly requestOptions?: Record<string, unknown> };
  readonly isGoogle: boolean;
  /** Throws for a request that the SDK would turn into several billed requests. */
  readonly refuse?: (params: Record<string, unknown>) => void;
}

function resolveMethod(root: unknown, path: string): { parent: unknown; fn: Method } {
  const names = path.split('.');
  let parent: unknown = root;
  for (let i = 0; i < names.length - 1; i += 1) {
    if (parent === null || typeof parent !== 'object') {
      throw new UsageError(`provider client has no method path ${path}`);
    }
    parent = (parent as Record<string, unknown>)[names[i]!];
  }
  const last = names[names.length - 1]!;
  if (parent === null || typeof parent !== 'object') {
    throw new UsageError(`provider client has no method path ${path}`);
  }
  const fn = (parent as Record<string, unknown>)[last];
  if (typeof fn !== 'function') {
    throw new UsageError(`provider client method ${path} is not callable`);
  }
  return { parent, fn: fn as Method };
}

function stainlessProfile(
  client: unknown,
  defaultProfile: RetryProfile,
): ProviderProfileResult {
  const record = isRecord(client) || typeof client === 'object' ? (client as Record<string, unknown>) : {};
  const retries = record['maxRetries'];
  const maxRetries =
    typeof retries === 'number' && Number.isInteger(retries) && retries >= 0 ? retries : 2;
  return { profile: defaultProfile, maxRetries };
}

function retryOptionsFromConfig(value: unknown): Record<string, unknown> | null {
  if (!isRecord(value)) return null;
  const http = value['httpOptions'] ?? value['http_options'];
  if (!isRecord(http)) return null;
  const retry = http['retryOptions'] ?? http['retry_options'];
  return isRecord(retry) && Object.keys(retry).length > 0 ? retry : null;
}

function genaiProfileFromOptions(options: Record<string, unknown>): ProviderProfileResult {
  if (Object.keys(options).length === 0) {
    return { profile: NO_RETRY, maxRetries: 0 };
  }
  const attemptsRaw = options['attempts'];
  const attempts =
    attemptsRaw === undefined || attemptsRaw === null
      ? 5
      : Math.max(Number(attemptsRaw), 1);
  const numberOption = (key: string, fallback: number): number => {
    const found = options[key];
    return found === undefined || found === null ? fallback : Number(found);
  };
  const statuses = Array.isArray(options['httpStatusCodes'])
    ? (options['httpStatusCodes'] as unknown[]).map(Number)
    : undefined;
  const profile = new GenaiProfile({
    statuses,
    initialDelay: numberOption('initialDelay', 1.0),
    maxDelay: numberOption('maxDelay', 60.0),
    expBase: numberOption('expBase', 2.0),
    jitter: numberOption('jitter', 1.0),
  });
  return { profile, maxRetries: attempts - 1 };
}

function genaiProfile(client: unknown, params: Record<string, unknown>): ProviderProfileResult {
  const config = params['config'];
  const requestRetry = retryOptionsFromConfig(config);
  if (requestRetry !== null) return genaiProfileFromOptions(requestRetry);
  const apiClient =
    isRecord(client) && client['apiClient'] !== null && typeof client['apiClient'] === 'object'
      ? (client['apiClient'] as Record<string, unknown>)
      : null;
  const clientOptions =
    apiClient !== null && isRecord(apiClient['clientOptions'])
      ? (apiClient['clientOptions'] as Record<string, unknown>)
      : null;
  const httpOptions = clientOptions?.['httpOptions'];
  let retryOptions: Record<string, unknown> | null = null;
  if (isRecord(httpOptions) && isRecord(httpOptions['retryOptions'])) {
    retryOptions = httpOptions['retryOptions'] as Record<string, unknown>;
  } else if (isRecord(client) && isRecord(client['httpOptions']) && isRecord((client['httpOptions'] as Record<string, unknown>)['retryOptions'])) {
    retryOptions = (client['httpOptions'] as Record<string, unknown>)['retryOptions'] as Record<string, unknown>;
  }
  return genaiProfileFromOptions(retryOptions ?? {});
}

function openaiShape(params: Record<string, unknown>): Record<string, unknown> {
  return plainValue(params) as Record<string, unknown>;
}

function openaiPrepare(
  params: Record<string, unknown>,
  options: {
    readonly stream: boolean;
    readonly retryCount: number;
    readonly signal?: AbortSignal;
    readonly requestOptions?: Record<string, unknown>;
    readonly onWarning?: (message: string) => void;
  },
  chat: boolean,
): { readonly callParams: unknown; readonly requestOptions?: Record<string, unknown> } {
  const sent: Record<string, unknown> = { ...params };
  if (options.stream) {
    sent['stream'] = true;
    if (chat) {
      const rawOptions = sent['stream_options'];
      const streamOptions: Record<string, unknown> = isRecord(rawOptions) ? { ...rawOptions } : {};
      if (streamOptions['include_usage'] === false) {
        options.onWarning?.(
          'stream_options.include_usage=false: the stream carries no usage and the attempt ' +
            'will be recorded uncertain (its full hold stays reserved)',
        );
      } else {
        streamOptions['include_usage'] = true;
      }
      sent['stream_options'] = streamOptions;
    }
  }
  const baseRequestOptions: Record<string, unknown> = { ...(options.requestOptions ?? {}) };
  const rawHeaders = baseRequestOptions['headers'];
  const headers: Record<string, string> = {};
  if (rawHeaders instanceof Headers) {
    rawHeaders.forEach((value, key) => {
      headers[key] = value;
    });
  } else if (isRecord(rawHeaders)) {
    for (const [key, value] of Object.entries(rawHeaders)) {
      if (value !== undefined) headers[key] = String(value);
    }
  } else if (Array.isArray(rawHeaders)) {
    for (const pair of rawHeaders) {
      if (Array.isArray(pair) && pair.length >= 2) headers[String(pair[0])] = String(pair[1]);
    }
  }
  if (!Object.keys(headers).some((key) => key.toLowerCase() === 'x-stainless-retry-count')) {
    headers['x-stainless-retry-count'] = String(options.retryCount);
  }
  baseRequestOptions['headers'] = headers;
  baseRequestOptions['maxRetries'] = 0;
  const existingSignal = baseRequestOptions['signal'];
  if (options.signal !== undefined) {
    if (existingSignal instanceof AbortSignal && existingSignal !== options.signal) {
      baseRequestOptions['signal'] = AbortSignal.any([existingSignal, options.signal]);
    } else {
      baseRequestOptions['signal'] = options.signal;
    }
  }
  return { callParams: sent, requestOptions: baseRequestOptions };
}

/**
 * `@google/genai` can make several billed requests inside one `generateContent`, of which only
 * the first would have been admitted. Given callable tools (or MCP clients), it calls them and
 * asks the model again, up to ten times. With `automaticContinuation` it resumes a generation
 * that is not finished.
 */
function googleRefuse(params: Record<string, unknown>): void {
  const config = params['config'];
  if (config === null || typeof config !== 'object') return;
  const { tools, automaticFunctionCalling, automaticContinuation } = config as Record<string, unknown>;
  if (automaticContinuation) {
    throw new UsageError(
      'automaticContinuation makes several billed requests in one call, and each needs its own ' +
        'admission. Leave it out, and when a response ends with CONTINUATION pass its ' +
        'continuationToken in the config of another call',
    );
  }
  const callable =
    Array.isArray(tools) &&
    tools.some(
      (tool: unknown) =>
        tool !== null &&
        typeof tool === 'object' &&
        typeof (tool as Record<string, unknown>)['callTool'] === 'function',
    );
  if (!callable) return;
  const automatic = (automaticFunctionCalling ?? {}) as Record<string, unknown>;
  const limit = automatic['maximumRemoteCalls'];
  if (!automatic['disable'] && !(typeof limit === 'number' && limit <= 1)) {
    throw new UsageError(
      'automatic function calling makes several billed requests in one call, and each needs its ' +
        'own admission. Set automaticFunctionCalling: { disable: true } in the config, run the ' +
        'returned function calls yourself and send the results in another call',
    );
  }
}

function googlePrepare(
  params: Record<string, unknown>,
  options: {
    readonly stream: boolean;
    readonly retryCount: number;
    readonly signal?: AbortSignal;
    readonly requestOptions?: Record<string, unknown>;
    readonly onWarning?: (message: string) => void;
  },
): { readonly callParams: unknown; readonly requestOptions?: Record<string, unknown> } {
  const rawConfig = params['config'];
  const config: Record<string, unknown> = isRecord(rawConfig) ? { ...rawConfig } : {};
  const rawHttp = config['httpOptions'];
  const httpOptions: Record<string, unknown> = isRecord(rawHttp) ? { ...rawHttp } : {};
  httpOptions['retryOptions'] = { attempts: 1 };
  config['httpOptions'] = httpOptions;
  config['automaticContinuation'] = false;
  if (options.signal !== undefined && config['abortSignal'] === undefined) {
    config['abortSignal'] = options.signal;
  }
  const callParams: Record<string, unknown> = { ...params, config };
  if (!isRecord(rawConfig) && rawConfig !== undefined && rawConfig !== null) {
    // Class instances (types.GenerateContentConfig) are copied structurally; ensure options survive.
    callParams['config'] = Object.assign({}, plainValue(rawConfig), config);
  }
  return { callParams, requestOptions: options.requestOptions };
}

function googleShape(params: Record<string, unknown>): Record<string, unknown> {
  const shaped: Record<string, unknown> = { ...params };
  const rawConfig = shaped['config'];
  if (rawConfig !== undefined && rawConfig !== null) {
    const plain = plainValue(rawConfig);
    if (isRecord(plain)) {
      const config = { ...plain };
      delete config['httpOptions'];
      delete config['http_options'];
      shaped['config'] = config;
    }
  }
  return shaped;
}

const OPENAI_CHAT_BINDING: Binding = {
  protocol: 'openai',
  api: 'chat.completions',
  method: 'chat.completions.create',
  streams: true,
  profile: (client) => stainlessProfile(client, OPENAI_RETRY),
  shape: openaiShape,
  prepare: (params, options) => openaiPrepare(params, options, true),
  isGoogle: false,
};

const OPENAI_RESPONSES_BINDING: Binding = {
  protocol: 'openai',
  api: 'responses',
  method: 'responses.create',
  streams: true,
  profile: (client) => stainlessProfile(client, OPENAI_RETRY),
  shape: openaiShape,
  prepare: (params, options) => openaiPrepare(params, options, false),
  isGoogle: false,
};

const OPENAI_EMBEDDINGS_BINDING: Binding = {
  protocol: 'openai',
  api: 'embeddings',
  method: 'embeddings.create',
  streams: false,
  profile: (client) => stainlessProfile(client, OPENAI_RETRY),
  shape: openaiShape,
  prepare: (params, options) => openaiPrepare(params, options, false),
  isGoogle: false,
};

const ANTHROPIC_MESSAGES_BINDING: Binding = {
  protocol: 'anthropic',
  api: 'messages',
  method: 'messages.create',
  streams: true,
  profile: (client) => stainlessProfile(client, ANTHROPIC_RETRY),
  shape: openaiShape,
  prepare: (params, options) => openaiPrepare(params, options, false),
  isGoogle: false,
};

const GOOGLE_GENERATE_BINDING: Binding = {
  protocol: 'google',
  api: 'generate_content',
  method: 'models.generateContent',
  streamMethod: 'models.generateContentStream',
  streams: true,
  profile: (client, params) => genaiProfile(client, params),
  shape: googleShape,
  prepare: (params, options) => googlePrepare(params, options),
  isGoogle: true,
  refuse: googleRefuse,
};

const BINDINGS = new Map<string, Binding>([
  ['openai/chat.completions', OPENAI_CHAT_BINDING],
  ['openai/responses', OPENAI_RESPONSES_BINDING],
  ['openai/embeddings', OPENAI_EMBEDDINGS_BINDING],
  ['anthropic/messages', ANTHROPIC_MESSAGES_BINDING],
  ['google/generate_content', GOOGLE_GENERATE_BINDING],
]);

export function bindingFor(protocol: string, api: string): Binding {
  const binding = BINDINGS.get(`${protocol}/${api}`);
  if (binding === undefined) {
    throw new UsageError(`no guarded call binding for ${protocol}/${api}`);
  }
  return binding;
}

export function endpointFor(
  provider: string,
  api: string,
  protocol: string,
  ignored: readonly string[],
): Endpoint {
  return { provider, api, protocol, ignored };
}

function requestIdOfResponse(response: unknown): string | null {
  if (isRecord(response)) {
    for (const key of ['_request_id', 'request_id', 'requestId']) {
      const value = response[key];
      if (typeof value === 'string' && value.length > 0) return value;
    }
    const headerSources = [response['headers'], (response['response'] as Record<string, unknown> | undefined)?.['headers'], (response['sdkHttpResponse'] as Record<string, unknown> | undefined)?.['headers']];
    for (const source of headerSources) {
      if (source instanceof Headers) {
        const found = source.get('x-request-id') ?? source.get('request-id') ?? source.get('x-goog-request-id');
        if (found) return found;
      } else if (isRecord(source)) {
        for (const key of ['x-request-id', 'request-id', 'x-goog-request-id']) {
          const value = source[key];
          if (typeof value === 'string' && value.length > 0) return value;
        }
      }
    }
    const id = response['id'];
    if (typeof id === 'string' && id.length > 0) return id;
  }
  return null;
}

function disableRetries(client: unknown): unknown {
  if (isRecord(client) && typeof client['withOptions'] === 'function') {
    try {
      return (client['withOptions'] as Method).call(client, { maxRetries: 0 });
    } catch {
      return client;
    }
  }
  return client;
}

export function resolveBound(
  ug: UsageGateClient,
  provider: string,
  api: string,
  protocol: string,
  params: Record<string, unknown>,
  options: GuardedCallOptions,
  binding: Binding,
): { bound: Bound; endpoint: Endpoint } {
  binding.refuse?.(params);
  const capability = ug.capability(provider, api);
  const endpoint = endpointFor(provider, api, protocol, capability.ignoredUsageCounters);
  if (options.bound !== undefined) {
    ug.requireDurableIfStrict(options.strict);
    if (options.bound.provider !== provider || options.bound.api !== api) {
      throw new UsageError('the bound was computed for a different provider endpoint');
    }
    return { bound: options.bound, endpoint };
  }
  const shaped = binding.shape(params);
  const bound = ug.quote(provider, api, shaped, { strict: options.strict });
  return { bound, endpoint };
}

/** What reads the usage of one answer of this endpoint. */
export function reporterFor(endpoint: Endpoint): UsageReporter {
  const { provider, api, protocol, ignored } = endpoint;
  return usageReporter(protocol, api, { provider, ignored });
}

function safeReport(
  ug: UsageGateClient,
  endpoint: Endpoint,
  response: unknown,
): UsageReport | null {
  try {
    return reporterFor(endpoint).respond(response);
  } catch (error) {
    ug.reportError(
      new Error(
        `usage extraction failed: the attempt is recorded uncertain (${error instanceof Error ? error.message : String(error)})`,
      ),
    );
    return null;
  }
}

async function settleSafely(
  ug: UsageGateClient,
  reservation: Reservation,
  usage: UsageReport | null,
  providerRequestId: string | null,
  httpStatus: number | null = null,
): Promise<void> {
  try {
    await reservation.settle(usage, { httpStatus, providerRequestId });
  } catch (error) {
    // The provider call already happened. Never surface a settlement-spool failure as a call
    // failure that would invite the application to retry and double-bill; the reservation
    // deadline makes the charge uncertain, and the error is reported to the operator hook.
    ug.reportError(error instanceof Error ? error : new Error(String(error)));
  }
}

function rawCall(
  binding: Binding,
  client: unknown,
  params: Record<string, unknown>,
  options: GuardedCallOptions,
  stream: boolean,
): Promise<unknown> | unknown {
  const profile = binding.profile(client, params);
  void profile;
  const prepared = binding.prepare(params, {
    stream,
    retryCount: 0,
    signal: options.signal,
    requestOptions: options.requestOptions,
    onWarning: options.onWarning,
  });
  const target = binding.isGoogle ? client : disableRetries(client);
  const methodName = stream && binding.streamMethod ? binding.streamMethod : binding.method;
  const { parent, fn } = resolveMethod(target, methodName);
  if (binding.isGoogle) {
    return fn.call(parent, prepared.callParams);
  }
  return fn.call(parent, prepared.callParams, prepared.requestOptions);
}

export async function guardedCall<T = unknown>(
  ug: UsageGateClient,
  provider: string,
  api: string,
  client: unknown,
  params: Record<string, unknown>,
  options: GuardedCallOptions = {},
): Promise<T> {
  const capability = ug.capability(provider, api);
  const protocol = capability.protocol || provider;
  const binding = bindingFor(protocol, api);
  if (isExternallyMetered()) {
    return (await rawCall(binding, client, params, options, false)) as T;
  }
  const { bound, endpoint } = resolveBound(ug, provider, api, protocol, params, options, binding);
  const profileResult = binding.profile(client, binding.shape(params));
  const profile = options.retryProfile ?? profileResult.profile;
  const maxRetries = options.maxRetries ?? profileResult.maxRetries;
  const reservation = ug.reserve(bound, options);
  const target = binding.isGoogle ? client : disableRetries(client);
  try {
    const response = await reservation.run(
      async (attempt: Attempt) => {
        const prepared = binding.prepare(params, {
          stream: false,
          retryCount: attempt.retriesTaken,
          signal: options.signal,
          requestOptions: options.requestOptions,
          onWarning: options.onWarning,
        });
        const { parent, fn } = resolveMethod(target, binding.method);
        if (binding.isGoogle) {
          return await (fn.call(parent, prepared.callParams) as Promise<unknown>);
        }
        return await (fn.call(parent, prepared.callParams, prepared.requestOptions) as Promise<unknown>);
      },
      {
        profile,
        maxRetries,
        signal: options.signal,
        sample: options.sample ?? ug.sample,
        inspect: inspectException,
      },
    );
    const usage = safeReport(ug, endpoint, response);
    await settleSafely(ug, reservation, usage, requestIdOfResponse(response), 200);
    return response as T;
  } catch (error) {
    await reservation.close().catch(() => undefined);
    throw error;
  }
}

export interface GuardedStream<T = unknown> extends AsyncIterable<T> {
  /** What the provider reported, once the stream has ended. The server interprets it. */
  readonly usage: UsageReport | null;
  readonly reservationId: string;
  next(): Promise<IteratorResult<T>>;
  return(value?: unknown): Promise<IteratorResult<T>>;
  close(): Promise<void>;
  [Symbol.asyncIterator](): AsyncIterator<T>;
}

class ProviderGuardedStream<T> implements GuardedStream<T> {
  private readonly ug: UsageGateClient;
  private readonly reservation: Reservation;
  private readonly raw: AsyncIterator<T>;
  private readonly reporter: UsageReporter;
  private readonly requestId: string | null;
  private readonly closer: () => Promise<void>;
  private readonly pending: T[];
  private finished = false;
  private settledUsage: UsageReport | null = null;

  constructor(params: {
    readonly ug: UsageGateClient;
    readonly reservation: Reservation;
    readonly raw: AsyncIterator<T>;
    readonly reporter: UsageReporter;
    readonly requestId: string | null;
    readonly closer: () => Promise<void>;
    readonly first: T[];
  }) {
    this.ug = params.ug;
    this.reservation = params.reservation;
    this.raw = params.raw;
    this.reporter = params.reporter;
    this.requestId = params.requestId;
    this.closer = params.closer;
    this.pending = [...params.first].reverse();
  }

  get usage(): UsageReport | null {
    return this.settledUsage;
  }

  get reservationId(): string {
    return this.reservation.reservationId;
  }

  [Symbol.asyncIterator](): AsyncIterator<T> {
    return this;
  }

  next(): Promise<IteratorResult<T>> {
    if (this.pending.length > 0) {
      return Promise.resolve({ done: false, value: this.pending.pop()! });
    }
    if (this.finished) {
      return Promise.resolve({ done: true, value: undefined });
    }
    return (async () => {
      try {
        const result = await this.raw.next();
        if (result.done) {
          await this.settle(false);
          return { done: true, value: undefined };
        }
        try {
          this.reporter.feed(result.value);
        } catch (error) {
          this.ug.reportError(
            new Error(
              `stream accounting failed for one event: ${error instanceof Error ? error.message : String(error)}`,
            ),
          );
        }
        return { done: false, value: result.value };
      } catch (error) {
        await this.settle(true);
        throw error;
      }
    })();
  }

  async return(value?: unknown): Promise<IteratorResult<T>> {
    await this.close();
    return { done: true, value: value as T };
  }

  async close(): Promise<void> {
    try {
      await this.settle(true);
    } finally {
      try {
        await this.closer();
      } catch (error) {
        this.ug.reportError(error instanceof Error ? error : new Error(String(error)));
      }
    }
  }

  async settle(interrupted: boolean): Promise<void> {
    if (this.finished) return;
    this.finished = true;
    this.settledUsage = this.reporter.report(interrupted);
    await settleSafely(this.ug, this.reservation, this.settledUsage, this.requestId);
  }
}

function closeRawStream(raw: unknown): Promise<void> {
  if (raw === null || typeof raw !== 'object') return Promise.resolve();
  const record = raw as Record<string, unknown>;
  const actions: Array<Promise<unknown>> = [];
  try {
    const controller = record['controller'] as { abort?: () => void } | undefined;
    if (controller && typeof controller.abort === 'function') {
      controller.abort();
    }
  } catch {
    // ignore
  }
  try {
    if (typeof record['return'] === 'function') {
      actions.push(Promise.resolve((record['return'] as () => unknown)()));
    }
  } catch {
    // ignore
  }
  try {
    if (typeof record['abort'] === 'function') {
      actions.push(Promise.resolve((record['abort'] as () => unknown)()));
    }
  } catch {
    // ignore
  }
  return Promise.allSettled(actions).then(() => undefined);
}

export async function guardedStream<T = unknown>(
  ug: UsageGateClient,
  provider: string,
  api: string,
  client: unknown,
  params: Record<string, unknown>,
  options: GuardedCallOptions = {},
): Promise<GuardedStream<T>> {
  const capability = ug.capability(provider, api);
  const protocol = capability.protocol || provider;
  const binding = bindingFor(protocol, api);
  if (!binding.streams) {
    throw new UsageError(`${provider}/${api} has no streaming variant`);
  }
  if (isExternallyMetered()) {
    const raw = await rawCall(binding, client, params, options, true) as Record<string, unknown>;
    const iterator = getAsyncIterator<T>(raw);
    const bypass: GuardedStream<T> = {
      usage: null,
      reservationId: '',
      next: () => iterator.next(),
      return: async (value?: unknown) =>
        iterator.return !== undefined ? iterator.return(value) : { done: true, value: undefined },
      close: () => closeRawStream(raw),
      [Symbol.asyncIterator](): AsyncIterator<T> {
        return bypass;
      },
    };
    return bypass;
  }
  const { bound, endpoint } = resolveBound(ug, provider, api, protocol, params, options, binding);
  const profileResult = binding.profile(client, binding.shape(params));
  const profile = options.retryProfile ?? profileResult.profile;
  const maxRetries = options.maxRetries ?? profileResult.maxRetries;
  const reservation = ug.reserve(bound, options);
  const reporter = reporterFor(endpoint);
  const target = binding.isGoogle ? client : disableRetries(client);
  await reservation.open(options.signal);
  let rawStream: unknown = null;
  let iterator: AsyncIterator<T> | null = null;
  let first: T[] = [];
  try {
    await reservation.run(
      async (attempt: Attempt) => {
        const prepared = binding.prepare(params, {
          stream: true,
          retryCount: attempt.retriesTaken,
          signal: options.signal,
          requestOptions: options.requestOptions,
          onWarning: options.onWarning,
        });
        const streamMethod = binding.streamMethod ?? binding.method;
        const { parent, fn } = resolveMethod(target, streamMethod);
        if (binding.isGoogle) {
          rawStream = await (fn.call(parent, prepared.callParams) as Promise<unknown>);
        } else {
          rawStream = await (fn.call(parent, prepared.callParams, prepared.requestOptions) as Promise<unknown>);
        }
        iterator = getAsyncIterator<T>(rawStream);
        next: {
          const result = await iterator.next();
          if (result.done) {
            first = [];
            break next;
          }
          try {
            reporter.feed(result.value);
          } catch (error) {
            ug.reportError(error instanceof Error ? error : new Error(String(error)));
          }
          first = [result.value];
        }
      },
      {
        profile,
        maxRetries,
        signal: options.signal,
        sample: options.sample ?? ug.sample,
        inspect: inspectException,
      },
    );
  } catch (error) {
    await reservation.close().catch(() => undefined);
    throw error;
  }
  if (iterator === null) {
    await reservation.close().catch(() => undefined);
    throw new UsageError('stream call finished without a stream');
  }
  const stream = new ProviderGuardedStream<T>({
    ug,
    reservation,
    raw: iterator,
    reporter,
    requestId: requestIdOfResponse(rawStream),
    closer: () => closeRawStream(rawStream),
    first,
  });
  if (first.length === 0) {
    await stream.settle(false);
  }
  return stream;
}

function getAsyncIterator<T>(value: unknown): AsyncIterator<T> {
  if (value === null || typeof value !== 'object') {
    throw new UsageError('provider SDK did not return an async iterable stream');
  }
  const iterable = value as { [Symbol.asyncIterator]?: () => AsyncIterator<T> };
  const method = iterable[Symbol.asyncIterator];
  if (typeof method === 'function') {
    return method.call(value);
  }
  throw new UsageError('provider SDK did not return an async iterable stream');
}


export { BINDINGS, NonBillableRegistry };
