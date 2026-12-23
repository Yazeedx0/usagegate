import { InvalidUsageError } from './errors.js';
import { isRecord } from './json.js';
import { isIdentifier } from './measurement.js';
import { characters, clipCharacters, formatIsoTimestamp, storable } from './text.js';
import { SDK_VERSION } from './version.js';

// What the server learns about a provider's answer: the provider's own usage counters, without
// content and without interpretation (contracts/conformance/usage.json and streaming.json). Which
// counters overlap, what they cost and whether they are final is decided there, so correcting it
// needs no new SDK.

export const REPORT_VERSION = 1;
/** Recorded with reported usage: which reader produced the report. */
const SDK = `usagegate-typescript ${SDK_VERSION}`;
const INT64_MAX = (1n << 63n) - 1n;
const MAX_INTEGER = 10n ** 64n;
const MAX_DEPTH = 4;
const MAX_ENTRIES = 128;
const MAX_ITEM_TYPES = 32;
const MAX_ITEMS = 10 ** 6;
/** Stands for text or a field name that is not an identifier. It matches no price. */
const UNRECOGNIZED = 'unrecognized';
const FIELD_NAME = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
/** Usage fields whose text decides a price, or which price a counter beside it has. */
const LABELS = new Set([
  'service_tier',
  'serviceTier',
  'traffic_type',
  'trafficType',
  'speed',
  'inference_geo',
  'modality',
  'type',
]);

/** How a stream ended, as observed. Whether usage is final follows from it, on the server. */
export interface StreamEnd {
  /** The caller stopped reading, or the connection broke. */
  readonly interrupted: boolean;
  /** The provider sent an error event. */
  readonly errored: boolean;
  /** The provider said that the generation is over. */
  readonly ended: boolean;
  /** The usage that arrived last covers the whole generation. */
  readonly totals: boolean;
}

/** The usage a provider reported for one attempt, not interpreted. */
export interface UsageReport {
  readonly provider: string;
  readonly api: string;
  /** Whose response format the answer has (differs for compatible APIs). */
  readonly protocol: string;
  readonly model: string | null;
  /** The provider's usage object without anything but its counters, or null if there was none. */
  readonly usage: Readonly<Record<string, unknown>> | null;
  /** Executed tier, where it is reported beside the usage object. */
  readonly serviceTier: string | null;
  readonly status: string | null;
  /** Number of output items by type: some are billed per call. */
  readonly items: Readonly<Record<string, number>>;
  /** Events or usage objects that could not be read. */
  readonly unreadable: number;
  /** Null if the answer was not streamed. */
  readonly stream: StreamEnd | null;
  /** The provider ran the request in a batch. */
  readonly batch: boolean;
  /** For providers the application registered: counters that repeat others. */
  readonly ignored: readonly string[];
}

export function isUsageReport(value: object): value is UsageReport {
  return 'unreadable' in value && 'protocol' in value;
}

/** The wire form inside a fact, with what is needed to price the report. */
export function reportToJson(
  report: UsageReport,
  context: {
    readonly modelRequested: string;
    readonly requested: Readonly<Record<string, string>>;
    readonly occurredAt: Date;
  },
): Record<string, unknown> {
  return {
    v: REPORT_VERSION,
    provider: report.provider,
    api: report.api,
    protocol: report.protocol,
    model_requested: context.modelRequested,
    model: report.model,
    requested: { ...context.requested },
    occurred_at: formatIsoTimestamp(context.occurredAt),
    usage: report.usage,
    service_tier: report.serviceTier,
    status: report.status,
    items: { ...report.items },
    unreadable: report.unreadable,
    stream: report.stream === null ? null : { ...report.stream },
    batch: report.batch,
    ignored: [...report.ignored],
    sdk: SDK,
  };
}

/** Text of a price-relevant field: an identifier, or a marker that no price matches. */
export function label(value: unknown): string | null {
  if (typeof value !== 'string' || value.length === 0) return null;
  return isIdentifier(value) ? value : UNRECOGNIZED;
}

/**
 * The provider's usage object without anything but its counters. Text survives only as a short
 * identifier in the few fields that decide a price. Fractions become decimal strings.
 */
export function projectUsage(usage: unknown): Record<string, unknown> {
  let left = MAX_ENTRIES;
  const project = (given: unknown, name: string, depth: number): unknown => {
    left -= 1;
    if (left < 0 || depth > MAX_DEPTH) throw new InvalidUsageError('usage is too large');
    const value = plain(given);
    if (Array.isArray(value)) return value.map((item) => project(item ?? null, name, depth + 1));
    if (!isRecord(value)) return scalar(value, name);
    const kept: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value)) {
      if (item === undefined) continue;
      const projected = project(item, key, depth + 1);
      if (projected === null) continue;
      if (FIELD_NAME.test(key)) kept[key] = projected;
      else if (positive(projected)) kept[UNRECOGNIZED] = 1;
    }
    return kept;
  };
  const projected = project(usage, '', 0);
  if (!isRecord(projected)) throw new InvalidUsageError('usage is not an object');
  return projected;
}

/** Provider SDKs may wrap plain JSON in classes. */
function plain(value: unknown): unknown {
  if (value === null || typeof value !== 'object') return value;
  const { toJSON } = value as { toJSON?: unknown };
  return typeof toJSON === 'function' ? (toJSON as () => unknown).call(value) : value;
}

function scalar(value: unknown, name: string): unknown {
  const kept = typeof value === 'string' ? value : number(value);
  // In a field for identifiers the server reads any text as one.
  if (typeof kept === 'string' && LABELS.has(name)) return label(kept) ?? '';
  return typeof value === 'string' ? '' : kept;
}

/** Keeps integers, booleans and null. Other numbers become text, so that nothing rounds them. */
function number(value: unknown): unknown {
  if (value === null || typeof value === 'boolean') return value;
  if (typeof value === 'bigint') {
    if (value >= -INT64_MAX && value <= INT64_MAX) return value;
    return value > -MAX_INTEGER && value < MAX_INTEGER ? String(value) : '';
  }
  if (typeof value === 'number') {
    if (Number.isSafeInteger(value)) return value === 0 ? 0 : value; // no negative zero
    // The provider's SDK already rounded such an integer. As text it is no counter, so the usage
    // counts as unreadable instead of slightly wrong.
    if (!Number.isFinite(value) || Math.abs(value) >= 1e64) return '';
    return Number.isInteger(value) ? String(BigInt(value)) : String(value);
  }
  return '';
}

/** Counts a projected value as the projection does. */
function entries(value: unknown): number {
  if (value === null || typeof value !== 'object') return 1;
  return Object.values(value).reduce<number>((sum, item) => sum + entries(item), 1);
}

function positive(value: unknown): boolean {
  if (isRecord(value)) return Object.values(value).some(positive);
  if (typeof value === 'string') return value !== '' && Number(value) > 0;
  return (typeof value === 'number' || typeof value === 'bigint') && value > 0;
}

function first(source: unknown, ...names: string[]): unknown {
  if (source === null || typeof source !== 'object') return null;
  for (const name of names) {
    const found = (source as Record<string, unknown>)[name];
    if (found !== undefined && found !== null) return found;
  }
  return null;
}

function text(source: unknown, ...names: string[]): string | null {
  const found = first(source, ...names);
  return typeof found === 'string' && found.length > 0 ? found : null;
}

function list(source: unknown, name: string): readonly unknown[] {
  const found = first(source, name);
  return Array.isArray(found) ? found : [];
}

export interface ReporterOptions {
  /** Who is paid, if it is not the one that defined the API. */
  readonly provider?: string;
  readonly ignored?: readonly string[];
}

/**
 * Reads the usage of one provider answer: `respond` for a complete one, or `feed` for every event
 * of a stream and then `report`. It keeps counters only, never an event.
 */
export abstract class UsageReporter {
  protected abstract readonly protocol: string;
  protected abstract readonly api: string;
  protected model: string | null = null;
  protected usage: Record<string, unknown> | null = null;
  protected serviceTier: string | null = null;
  protected status: string | null = null;
  protected items: Record<string, number> = {};
  protected unreadable = 0;
  protected errored = false;
  protected ended = false;
  protected totals = false;
  private closed: UsageReport | null = null;

  constructor(private readonly options: ReporterOptions = {}) {}

  /** The report of an answer that was not streamed. */
  respond(response: unknown): UsageReport {
    if (isRecord(response)) this.read(response);
    else this.unreadable += 1;
    return this.close(null);
  }

  /**
   * Take note of one stream event. Unexpected data never throws, because accounting must not
   * break the caller's iteration: it is counted, and then usage is not final.
   */
  feed(event: unknown): void {
    if (this.closed !== null) throw new Error('the stream was already reported');
    if (isRecord(event)) this.consume(event);
    else this.unreadable += 1;
  }

  /** Close the stream. `interrupted`: the caller stopped reading, or the connection broke. */
  report(interrupted = false): UsageReport {
    const { errored, ended, totals } = this;
    this.closed ??= this.close({ interrupted, errored, ended, totals });
    return this.closed;
  }

  private close(stream: StreamEnd | null): UsageReport {
    return {
      provider: this.options.provider ?? this.protocol,
      api: this.api,
      protocol: this.protocol,
      model: this.model,
      usage: this.usage,
      serviceTier: this.serviceTier,
      status: this.status,
      items: this.items,
      unreadable: Math.min(this.unreadable, MAX_ITEMS),
      stream,
      batch: false,
      ignored: [...new Set(this.options.ignored ?? [])].sort(),
    };
  }

  protected nameModel(source: unknown, ...names: string[]): void {
    const found = this.model === null ? text(source, ...names) : null;
    if (found !== null) this.model = clipCharacters(storable(found), 256) || null;
  }

  /** Usage objects are snapshots of the whole answer, never deltas: a later one replaces. */
  protected snapshot(usage: unknown): boolean {
    if (usage === null || usage === undefined) return false;
    try {
      this.usage = projectUsage(usage);
      return true;
    } catch {
      this.unreadable += 1;
      return false;
    }
  }

  protected count(kinds: readonly (string | null)[]): void {
    const counts = new Map<string, number>();
    for (const kind of kinds) {
      counts.set(kind ?? UNRECOGNIZED, (counts.get(kind ?? UNRECOGNIZED) ?? 0) + 1);
    }
    const most = [...counts].sort(([, a], [, b]) => b - a).slice(0, MAX_ITEM_TYPES);
    this.items = Object.fromEntries(most);
  }

  protected abstract read(response: Record<string, unknown>): void;
  protected abstract consume(event: Record<string, unknown>): void;
}

abstract class OpenAIReporter extends UsageReporter {
  protected readonly protocol = 'openai';

  protected read(response: Record<string, unknown>): void {
    this.nameModel(response, 'model');
    this.serviceTier = label(response['service_tier']);
    this.snapshot(response['usage']);
  }
}

/**
 * OpenAI sends usage only in one last chunk (without choices). Some compatible providers repeat
 * it in every chunk, as a running total. So usage is final only if it came with or after a finish
 * reason, or in a chunk without choices.
 */
class ChatCompletionsReporter extends OpenAIReporter {
  protected readonly api = 'chat.completions';

  protected consume(event: Record<string, unknown>): void {
    this.nameModel(event, 'model');
    this.serviceTier ??= label(event['service_tier']);
    this.errored ||= first(event, 'error') !== null;
    const usage = first(event, 'usage');
    const choices = list(event, 'choices');
    if (
      choices.some((choice) => text(choice, 'finish_reason') !== null) ||
      (usage !== null && choices.length === 0)
    ) {
      this.ended = true;
    }
    if (this.snapshot(usage)) this.totals = this.ended;
  }
}

const TERMINAL_EVENTS = new Set(['response.completed', 'response.incomplete', 'response.failed']);

/**
 * Only the terminal event of a stream holds a response object with usage, also if the response
 * failed or is incomplete. Events are numbered; repeated numbers are duplicates.
 */
class ResponsesReporter extends OpenAIReporter {
  protected readonly api = 'responses';
  private lastSequence = -1;

  protected override read(response: Record<string, unknown>): void {
    super.read(response);
    this.status = label(response['status']);
    this.count(list(response, 'output').map((item) => label(first(item, 'type'))));
  }

  protected consume(event: Record<string, unknown>): void {
    const sequence = first(event, 'sequence_number');
    if (sequence !== null) {
      if (typeof sequence !== 'number' || !Number.isInteger(sequence)) {
        this.unreadable += 1;
        return;
      }
      if (sequence <= this.lastSequence) return;
      this.lastSequence = sequence;
    }
    const kind = text(event, 'type');
    const response = first(event, 'response');
    this.nameModel(response, 'model');
    if (kind === 'error') {
      this.errored = true;
    } else if (kind !== null && TERMINAL_EVENTS.has(kind)) {
      if (isRecord(response)) {
        this.read(response);
        this.ended = true;
        this.totals = this.usage !== null;
      } else {
        this.unreadable += 1;
      }
    }
  }
}

class EmbeddingsReporter extends OpenAIReporter {
  protected readonly api = 'embeddings';

  protected consume(): void {
    this.unreadable += 1; // this API does not stream
  }
}

/**
 * `message_start` holds the input counters and a first output count. Every `message_delta` holds
 * **cumulative** counters, so a field replaces its earlier value. `message_stop` ends the message.
 */
class MessagesReporter extends UsageReporter {
  protected readonly protocol = 'anthropic';
  protected readonly api = 'messages';
  private started = false;

  protected read(response: Record<string, unknown>): void {
    this.nameModel(response, 'model');
    this.snapshot(response['usage']);
  }

  protected consume(event: Record<string, unknown>): void {
    const kind = text(event, 'type');
    if (kind === 'message_start' && !this.started) {
      this.started = true;
      const message = first(event, 'message');
      this.nameModel(message, 'model');
      this.merge(first(message, 'usage'));
    } else if (kind === 'message_delta' && !this.ended) {
      this.totals = this.merge(first(event, 'usage')) || this.totals;
    } else if (kind === 'message_stop') {
      this.ended = true;
    } else if (kind === 'error') {
      this.errored = true;
    }
  }

  private merge(usage: unknown): boolean {
    const before = this.usage;
    if (!this.snapshot(usage)) return false;
    const merged = { ...before, ...this.usage };
    if (entries(merged) > MAX_ENTRIES) {
      this.usage = before;
      this.unreadable += 1;
      return false;
    }
    this.usage = merged;
    return true;
  }
}

/**
 * Any chunk of a stream may hold usage, as a **cumulative snapshot**: the latest replaces earlier
 * ones. It is final if it came with a finish reason or after one.
 */
class GenerateContentReporter extends UsageReporter {
  protected readonly protocol = 'google';
  protected readonly api = 'generate_content';

  protected read(response: Record<string, unknown>): void {
    this.nameModel(response, 'model_version', 'modelVersion');
    this.snapshot(first(response, 'usage_metadata', 'usageMetadata'));
  }

  protected consume(event: Record<string, unknown>): void {
    this.nameModel(event, 'model_version', 'modelVersion');
    const finished = list(event, 'candidates').some(
      (candidate) => text(candidate, 'finish_reason', 'finishReason') !== null,
    );
    this.ended ||= finished;
    if (this.snapshot(first(event, 'usage_metadata', 'usageMetadata'))) this.totals = this.ended;
  }
}

/** Counters of the AI SDK itself, beside the provider's own usage object. */
const AI_SDK_COUNTERS = 'aiSdk';
const UNFINISHED = new Set(['error', 'interrupted', 'unknown']);

/**
 * What the Vercel AI SDK passes on: the provider's usage object in `usage.raw`, and its own
 * counters. Both are reported; the server prefers the provider's. `tools` are the tools of the
 * call: a call that the provider executed may have a price of its own.
 */
export class AiSdkReporter extends UsageReporter {
  protected readonly protocol = 'ai-sdk';
  private readonly calls: string[] = [];
  private readonly toolKinds = new Map<unknown, string>();

  constructor(
    protected readonly api: string,
    options: ReporterOptions,
    tools: readonly unknown[] = [],
  ) {
    super(options);
    for (const tool of tools) {
      const id = text(tool, 'id');
      if (id !== null) this.toolKinds.set(first(tool, 'name'), id.slice(id.indexOf('.') + 1));
    }
  }

  protected read(result: Record<string, unknown>): void {
    this.nameModel(result['response'], 'modelId');
    this.finish(result);
    for (const part of list(result, 'content')) this.countCall(part);
    this.count(this.calls);
  }

  protected consume(part: Record<string, unknown>): void {
    const kind = text(part, 'type');
    if (kind === 'response-metadata') {
      this.nameModel(part, 'modelId');
    } else if (kind === 'error') {
      this.errored = true;
    } else if (kind === 'tool-call') {
      this.countCall(part);
      this.count(this.calls);
    } else if (kind === 'finish') {
      // Without a reason of the provider the stream just stopped, and its counters may be early.
      const given = first(part, 'finishReason');
      const reason = isRecord(given) ? text(given, 'unified') : given;
      const unexplained = isRecord(given) && reason === 'other' && text(given, 'raw') === null;
      this.ended = typeof reason === 'string' && !UNFINISHED.has(reason) && !unexplained;
      this.totals = this.finish(part) && this.ended;
    }
  }

  private finish(source: Record<string, unknown>): boolean {
    for (const metadata of Object.values(first(source, 'providerMetadata') ?? {})) {
      this.serviceTier ??= label(first(metadata, 'serviceTier'));
    }
    const usage = first(source, 'usage');
    if (!isRecord(usage)) return usage !== null && this.snapshot(usage);
    const { raw, ...counters } = usage;
    return this.snapshot({ ...(isRecord(raw) ? raw : {}), [AI_SDK_COUNTERS]: counters });
  }

  private countCall(part: unknown): void {
    if (text(part, 'type') !== 'tool-call' || first(part, 'providerExecuted') !== true) return;
    const kind = `${this.toolKinds.get(first(part, 'toolName')) ?? UNRECOGNIZED}_call`;
    this.calls.push(isIdentifier(kind) ? kind : `${UNRECOGNIZED}_call`);
  }
}

const REPORTERS: ReadonlyMap<string, new (options?: ReporterOptions) => UsageReporter> = new Map<
  string,
  new (options?: ReporterOptions) => UsageReporter
>([
  ['openai/chat.completions', ChatCompletionsReporter],
  ['openai/responses', ResponsesReporter],
  ['openai/embeddings', EmbeddingsReporter],
  ['anthropic/messages', MessagesReporter],
  ['google/generate_content', GenerateContentReporter],
]);

/**
 * What reads the usage of one answer, to settle a reservation of your own:
 * `reservation.settle(usageReporter('openai', 'chat.completions').respond(response))`.
 * `protocol` is the provider whose response format it is.
 */
export function usageReporter(
  protocol: string,
  api: string,
  options: ReporterOptions = {},
): UsageReporter {
  const reporter = REPORTERS.get(`${protocol}/${api}`);
  if (reporter === undefined) {
    throw new InvalidUsageError(`the usage of ${protocol}/${api} answers cannot be read`);
  }
  for (const name of options.ignored ?? []) {
    if (!FIELD_NAME.test(name)) throw new InvalidUsageError('ignored must name usage counters');
  }
  if (characters(options.provider ?? protocol) > 256) {
    throw new InvalidUsageError('the provider name is too long');
  }
  return new reporter(options);
}
