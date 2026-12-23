import { createHash } from 'node:crypto';

import { FactError, InvalidUsageError, UsageError, UsageNotFinalError } from './errors.js';
import { isRecord } from './json.js';
import {
  isIdentifier,
  measurementToJson,
  type RequestMeasurement,
} from './measurement.js';
import { MAX_BOUND_NANO, toBigIntLossless } from './money.js';
import { reportToJson, type UsageReport } from './report.js';
import { characters, formatIsoTimestamp } from './text.js';
import { isUuid, isUuidV7, newUuidV7 } from './uuid.js';

/** Monetary and admission contract constants shared with the Python SDK and server. */
export const SCHEMA_VERSION = 1;
/** Facts that carry a usage report or a measurement. All others stay at version 1. */
const REPORTED_SCHEMA_VERSION = 2;
export const MAX_TAGS = 32;
export const MAX_TAG_LENGTH = 128;

export { characters, formatIsoTimestamp } from './text.js';
export const MAX_LEASE_SECONDS = 3600;
export const MAX_NAME_LENGTH = 256;
export const MAX_COUNT = Number.MAX_SAFE_INTEGER;
export const DEFAULT_LEASE_SECONDS = 600;
export { MAX_BOUND_NANO } from './money.js';
export const EXTEND_MARGIN_MS = 30_000;

export type BoundQuality = 'verified' | 'provisional' | 'partial';
export type UsageStatus = 'complete' | 'partial' | 'missing';
export type AttemptOutcome =
  | 'uncertain'
  | 'not_dispatched'
  | 'rejected_unbilled'
  | 'lower_bound'
  | 'exact'
  /** What the provider reported is in the fact; the server decides what it proves. */
  | 'reported';

export type FactKind =
  | 'attempt_intent'
  | 'attempt_finished'
  | 'reservation_abandoned'
  | 'reservation_settled'
  | 'reservation_released'
  | 'lease_debit'
  | 'lease_returned'
  | 'unenforced_call';

export type Conditions = Readonly<Record<string, string>>;

export type Quantities = Readonly<Record<string, number>>;

export const DIMENSIONS: ReadonlySet<string> = new Set([
  ...['text', 'audio', 'image', 'video'].flatMap((modality) => [
    `input.${modality}`,
    `input.cache_read.${modality}`,
    `input.tool.${modality}`,
  ]),
  'input.cache_write.text',
  'input.cache_write_5m.text',
  'input.cache_write_30m.text',
  'input.cache_write_1h.text',
  'input.cache_write_12h.text',
  'output.reasoning',
  ...['text', 'audio', 'image', 'video'].map((modality) => `output.${modality}`),
  'tool.web_search.calls',
  'tool.web_fetch.calls',
  'tool.file_search.calls',
  'tool.code_interpreter.sessions',
  'tool.image_generation.calls',
  'storage.cache.token_hours',
]);

export function requireDimension(name: unknown): string {
  if (typeof name !== 'string' || !DIMENSIONS.has(name)) {
    throw new InvalidUsageError(`unknown billable dimension ${JSON.stringify(name)}`);
  }
  return name;
}

export function requireCount(label: string, value: unknown): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0 || value > MAX_COUNT) {
    throw new InvalidUsageError(
      `${label} must be an integer in [0, ${MAX_COUNT}], got ${JSON.stringify(value)}`,
    );
  }
  return value;
}

function normalizeQuantities(label: string, value: Quantities | undefined): Quantities {
  if (value === undefined) {
    return {};
  }
  const result: Record<string, number> = {};
  for (const key of Object.keys(value).sort()) {
    requireDimension(key);
    result[key] = requireCount(`${label}[${key}]`, value[key]);
  }
  return result;
}

function normalizeConditions(value: Conditions | undefined): Conditions {
  if (value === undefined) {
    return {};
  }
  const result: Record<string, string> = {};
  for (const key of Object.keys(value).sort()) {
    const found = value[key];
    if (typeof found !== 'string' || found.length === 0) {
      throw new InvalidUsageError(`attribute ${JSON.stringify(key)} needs a non-empty string value`);
    }
    result[key] = found;
  }
  return result;
}

export interface UsageRecordInit {
  readonly provider: string;
  readonly api: string;
  readonly model: string | null;
  readonly status: UsageStatus;
  readonly confirmed?: Quantities;
  readonly lowerBounds?: Quantities;
  readonly estimated?: Quantities;
  readonly unknown?: readonly string[];
  readonly attributes?: Conditions;
  readonly source: string;
  readonly notes?: readonly string[];
}

/**
 * Normalized usage of one provider attempt, with its evidence class kept explicit.
 * Only finalized provider-reported usage (`complete`) is billable.
 */
export class UsageRecord {
  readonly provider: string;
  readonly api: string;
  readonly model: string | null;
  readonly status: UsageStatus;
  readonly confirmed: Quantities;
  readonly lowerBounds: Quantities;
  readonly estimated: Quantities;
  readonly unknown: readonly string[];
  readonly attributes: Conditions;
  readonly source: string;
  readonly notes: readonly string[];

  constructor(init: UsageRecordInit) {
    this.provider = init.provider;
    this.api = init.api;
    this.model = init.model;
    this.source = init.source;
    if (init.status !== 'complete' && init.status !== 'partial' && init.status !== 'missing') {
      throw new InvalidUsageError(`invalid usage status ${JSON.stringify(init.status)}`);
    }
    this.status = init.status;
    this.confirmed = normalizeQuantities('confirmed', init.confirmed);
    this.lowerBounds = normalizeQuantities('lower_bounds', init.lowerBounds);
    this.estimated = normalizeQuantities('estimated', init.estimated);
    const unknown = [...new Set(init.unknown ?? [])].sort();
    for (const dimension of unknown) {
      requireDimension(dimension);
    }
    this.unknown = unknown;
    this.attributes = normalizeConditions(init.attributes);
    this.notes = [...(init.notes ?? [])];

    const confirmedDims = Object.keys(this.confirmed);
    const lowerDims = Object.keys(this.lowerBounds);
    for (const dim of confirmedDims) {
      if (lowerDims.includes(dim)) {
        throw new InvalidUsageError('a dimension cannot be both confirmed and a lower bound');
      }
    }
    if (this.status === 'complete' && (lowerDims.length > 0 || unknown.length > 0)) {
      throw new InvalidUsageError('COMPLETE usage cannot carry lower bounds or unknown dimensions');
    }
    if (this.status === 'partial' && lowerDims.length === 0 && unknown.length === 0) {
      throw new InvalidUsageError('PARTIAL usage must name lower bounds or unknown dimensions');
    }
    if (this.status === 'missing' && (confirmedDims.length > 0 || lowerDims.length > 0)) {
      throw new InvalidUsageError('MISSING usage cannot carry provider-reported quantities');
    }
  }

  quantity(dimension: string): number | undefined {
    requireDimension(dimension);
    return this.confirmed[dimension];
  }

  /** Final provider-reported quantities; throws when usage is not COMPLETE (R8). */
  billable(): Quantities {
    if (this.status !== 'complete') {
      throw new UsageNotFinalError(`usage is ${this.status}; final usage is unknown`);
    }
    return this.confirmed;
  }

  lowerBoundBillable(): Quantities {
    if (this.status === 'missing') {
      return {};
    }
    const merged: Record<string, number> = { ...this.confirmed, ...this.lowerBounds };
    const sorted: Record<string, number> = {};
    for (const key of Object.keys(merged).sort()) {
      sorted[key] = merged[key] ?? 0;
    }
    return sorted;
  }

  toJSON(): Record<string, unknown> {
    return {
      provider: this.provider,
      api: this.api,
      model: this.model,
      status: this.status,
      confirmed: { ...this.confirmed },
      lower_bounds: { ...this.lowerBounds },
      estimated: { ...this.estimated },
      unknown: [...this.unknown],
      attributes: { ...this.attributes },
      source: this.source,
      notes: [...this.notes],
    };
  }
}

export interface UsageFactInit {
  readonly provider: string;
  readonly api: string;
  readonly modelRequested: string;
  readonly model: string | null;
  readonly status: UsageStatus;
  readonly confirmed?: Quantities;
  readonly lowerBounds?: Quantities;
  readonly estimated?: Quantities;
  readonly unknown?: readonly string[];
  readonly attributes?: Conditions;
  readonly requested?: Conditions;
  readonly occurredAt: Date;
  readonly source: string;
}

/** Normalized usage as carried inside one durable Fact (wire schema v1). */
export class UsageFact {
  readonly provider: string;
  readonly api: string;
  readonly modelRequested: string;
  readonly model: string | null;
  readonly status: UsageStatus;
  readonly confirmed: Quantities;
  readonly lowerBounds: Quantities;
  readonly estimated: Quantities;
  readonly unknown: readonly string[];
  readonly attributes: Conditions;
  readonly requested: Conditions;
  readonly occurredAt: Date;
  readonly source: string;

  constructor(init: UsageFactInit) {
    const record = new UsageRecord({
      provider: init.provider,
      api: init.api,
      model: init.model,
      status: init.status,
      confirmed: init.confirmed,
      lowerBounds: init.lowerBounds,
      estimated: init.estimated,
      unknown: init.unknown,
      attributes: init.attributes,
      source: init.source,
    });
    for (const [label, value] of [
      ['provider', init.provider],
      ['api', init.api],
      ['model_requested', init.modelRequested],
      ['source', init.source],
    ] as const) {
      if (typeof value !== 'string' || value.length === 0 || characters(value) > 256) {
        throw new FactError(`${label} must be a non-empty string of at most 256 characters`);
      }
    }
    if (init.model !== null && (init.model.length === 0 || characters(init.model) > 256)) {
      throw new FactError('model must be a non-empty string of at most 256 characters');
    }
    if (!(init.occurredAt instanceof Date) || Number.isNaN(init.occurredAt.getTime())) {
      throw new FactError('occurred_at must be a valid timezone-aware timestamp');
    }
    this.provider = record.provider;
    this.api = record.api;
    this.modelRequested = init.modelRequested;
    this.model = init.model;
    this.status = record.status;
    this.confirmed = record.confirmed;
    this.lowerBounds = record.lowerBounds;
    this.estimated = record.estimated;
    this.unknown = record.unknown;
    this.attributes = record.attributes;
    this.requested = normalizeConditions(init.requested);
    this.occurredAt = init.occurredAt;
    this.source = record.source;
  }

  static fromRecord(
    record: UsageRecord,
    params: {
      readonly modelRequested: string;
      readonly occurredAt: Date;
      readonly requested?: Conditions;
    },
  ): UsageFact {
    return new UsageFact({
      provider: record.provider,
      api: record.api,
      modelRequested: params.modelRequested,
      model: record.model,
      status: record.status,
      confirmed: record.confirmed,
      lowerBounds: record.lowerBounds,
      estimated: record.estimated,
      unknown: record.unknown,
      attributes: record.attributes,
      requested: params.requested,
      occurredAt: params.occurredAt,
      source: record.source,
    });
  }

  toUsageRecord(): UsageRecord {
    return new UsageRecord({
      provider: this.provider,
      api: this.api,
      model: this.model,
      status: this.status,
      confirmed: this.confirmed,
      lowerBounds: this.lowerBounds,
      estimated: this.estimated,
      unknown: this.unknown,
      attributes: this.attributes,
      source: this.source,
    });
  }

  toJsonDict(): Record<string, unknown> {
    return {
      provider: this.provider,
      api: this.api,
      model_requested: this.modelRequested,
      model: this.model,
      status: this.status,
      confirmed: { ...this.confirmed },
      lower_bounds: { ...this.lowerBounds },
      estimated: { ...this.estimated },
      unknown: [...this.unknown],
      attributes: { ...this.attributes },
      requested: { ...this.requested },
      occurred_at: formatIsoTimestamp(this.occurredAt),
      source: this.source,
    };
  }
}

export interface ReleaseEvidence {
  readonly spoolInstanceId: string;
  readonly highestLocalSeq: number;
  readonly integrityOk: boolean;
  readonly gapFree: boolean;
}

/** What an admission request would have said about a call that was not admitted online. */
export interface OfflineCall {
  readonly logicalCallId: string;
  readonly boundNano: bigint;
  readonly boundQuality: BoundQuality;
  readonly provider: string;
  readonly api: string;
  readonly model: string;
  readonly leaseSeconds: number;
  /** What the bound was computed from, and the id of the rates, if it was computed here. */
  readonly measurement?: RequestMeasurement;
  readonly envelopeId?: string;
}

/** A provider's usage report with what is needed to price it. */
export interface ReportedUsage {
  readonly report: UsageReport;
  readonly modelRequested: string;
  readonly requested: Conditions;
  readonly occurredAt: Date;
}

export interface FactInit {
  readonly eventId?: string;
  readonly instanceId: string;
  readonly localSeq: number;
  readonly sequence: number;
  readonly reservationId: string;
  readonly occurredAt: Date;
  readonly kind: FactKind;
  readonly attemptNo?: number | null;
  readonly intentId?: string | null;
  readonly outcome?: AttemptOutcome | null;
  readonly httpStatus?: number | null;
  readonly providerRequestId?: string | null;
  readonly errorClass?: string | null;
  readonly usage?: UsageFact | null;
  readonly report?: ReportedUsage | null;
  readonly attempts?: number | null;
  readonly tags?: Conditions | null;
  readonly evidence?: ReleaseEvidence | null;
  readonly call?: OfflineCall | null;
  readonly leaseId?: string | null;
  readonly leaseSeq?: number | null;
  readonly returnKey?: string | null;
  readonly activationId?: string | null;
}

/** The optional fields each kind may carry. Anything else is refused, as the server does. */
const FACT_FIELDS = {
  attempt_intent: ['attemptNo', 'intentId'],
  attempt_finished: [
    'attemptNo',
    'intentId',
    'outcome',
    'httpStatus',
    'providerRequestId',
    'errorClass',
    'usage',
    'report',
  ],
  reservation_abandoned: [],
  reservation_settled: ['attempts', 'tags'],
  reservation_released: ['evidence'],
  lease_debit: ['call', 'tags', 'leaseId', 'leaseSeq'],
  lease_returned: ['leaseSeq', 'returnKey'],
  unenforced_call: ['call', 'tags', 'activationId'],
} as const satisfies Record<FactKind, readonly (keyof FactInit)[]>;
const OPTIONAL_FIELDS = [...new Set(Object.values(FACT_FIELDS).flat())];
const RETURN_KEY_RE = /^[0-9a-f]{64}$/;

const INSTANCE_ID_RE = /^[A-Za-z0-9._:-]{1,96}$/;

export function validateInstanceId(value: string): string {
  if (!INSTANCE_ID_RE.test(value)) {
    throw new FactError('instance_id must be 1-96 characters of [A-Za-z0-9._:-]');
  }
  return value;
}

/** One immutable fact in the SDK's spool and the server's inbox. */
export class Fact {
  readonly eventId: string;
  readonly instanceId: string;
  readonly localSeq: number;
  readonly sequence: number;
  readonly reservationId: string;
  readonly occurredAt: Date;
  readonly kind: FactKind;
  readonly attemptNo: number | null;
  readonly intentId: string | null;
  readonly outcome: AttemptOutcome | null;
  readonly httpStatus: number | null;
  readonly providerRequestId: string | null;
  readonly errorClass: string | null;
  readonly usage: UsageFact | null;
  readonly report: ReportedUsage | null;
  readonly attempts: number | null;
  readonly tags: Conditions | null;
  readonly evidence: ReleaseEvidence | null;
  readonly call: OfflineCall | null;
  readonly leaseId: string | null;
  readonly leaseSeq: number | null;
  readonly returnKey: string | null;
  readonly activationId: string | null;

  constructor(init: FactInit) {
    const eventId = init.eventId ?? newUuidV7();
    if (!isUuidV7(eventId)) {
      throw new FactError(`event_id must be a UUIDv7, got ${JSON.stringify(eventId)}`);
    }
    if (!isUuidV7(init.reservationId)) {
      throw new FactError(`reservation_id must be a UUIDv7, got ${JSON.stringify(init.reservationId)}`);
    }
    validateInstanceId(init.instanceId);
    if (!Number.isInteger(init.localSeq) || init.localSeq < 1) {
      throw new FactError('local_seq must be a positive integer');
    }
    if (!Number.isInteger(init.sequence) || init.sequence < 1) {
      throw new FactError('sequence must be a positive integer');
    }
    if (
      init.attemptNo !== undefined &&
      init.attemptNo !== null &&
      (!Number.isInteger(init.attemptNo) || init.attemptNo < 1 || init.attemptNo > 1000)
    ) {
      throw new FactError('attempt_no must be an integer in [1, 1000]');
    }
    if (
      init.httpStatus !== undefined &&
      init.httpStatus !== null &&
      (!Number.isInteger(init.httpStatus) || init.httpStatus < 100 || init.httpStatus > 599)
    ) {
      throw new FactError('http_status must be an integer in [100, 599]');
    }
    if (init.intentId !== undefined && init.intentId !== null && !isUuidV7(init.intentId)) {
      throw new FactError(`intent_id must be a UUIDv7, got ${JSON.stringify(init.intentId)}`);
    }
    this.eventId = eventId;
    this.instanceId = init.instanceId;
    this.localSeq = init.localSeq;
    this.sequence = init.sequence;
    this.reservationId = init.reservationId;
    this.occurredAt = init.occurredAt;
    this.kind = init.kind;
    this.attemptNo = init.attemptNo ?? null;
    this.intentId = init.intentId ?? null;
    this.outcome = init.outcome ?? null;
    this.httpStatus = init.httpStatus ?? null;
    this.providerRequestId = init.providerRequestId ?? null;
    this.errorClass = init.errorClass ?? null;
    this.usage = init.usage ?? null;
    this.report = init.report ?? null;
    this.attempts = init.attempts ?? null;
    this.tags = init.tags === undefined || init.tags === null ? null : normalizeConditions(init.tags);
    this.evidence = init.evidence ?? null;
    this.call = init.call ?? null;
    this.leaseId = init.leaseId ?? null;
    this.leaseSeq = init.leaseSeq ?? null;
    this.returnKey = init.returnKey ?? null;
    this.activationId = init.activationId ?? null;
    this.validate();
  }

  private validate(): void {
    const allowed: readonly string[] | undefined = FACT_FIELDS[this.kind];
    if (allowed === undefined) throw new FactError(`unknown fact kind ${String(this.kind)}`);
    const extra = OPTIONAL_FIELDS.filter((name) => !allowed.includes(name) && this[name] !== null);
    if (extra.length > 0) {
      throw new FactError(`${this.kind} must not carry ${extra.join(', ')}`);
    }
    if (this.kind === 'attempt_intent') {
      if (this.attemptNo === null || this.intentId === null) {
        throw new FactError('attempt_intent needs attempt_no and intent_id');
      }
    } else if (this.kind === 'attempt_finished') {
      if (this.attemptNo === null || this.intentId === null || this.outcome === null) {
        throw new FactError('attempt_finished needs attempt_no, intent_id and outcome');
      }
      if ((this.outcome === 'reported') !== (this.report !== null)) {
        throw new FactError('a reported attempt, and no other, carries a usage report');
      }
      if (this.outcome === 'exact') {
        if (
          this.usage === null ||
          this.usage.status !== 'complete' ||
          Object.keys(this.usage.confirmed).length === 0
        ) {
          throw new FactError('an exact attempt needs COMPLETE usage with confirmed quantities');
        }
      } else if (this.outcome === 'lower_bound') {
        if (
          this.usage === null ||
          (Object.keys(this.usage.confirmed).length === 0 &&
            Object.keys(this.usage.lowerBounds).length === 0)
        ) {
          throw new FactError('a lower_bound attempt needs provider-reported quantities');
        }
      } else if (this.outcome === 'uncertain') {
        if (
          this.usage !== null &&
          (Object.keys(this.usage.confirmed).length > 0 ||
            Object.keys(this.usage.lowerBounds).length > 0)
        ) {
          throw new FactError(
            'an uncertain attempt cannot carry provider-reported quantities; use lower_bound or exact',
          );
        }
      } else if (this.usage !== null) {
        throw new FactError(`a ${this.outcome} attempt carries no normalized usage`);
      } else if (
        this.outcome === 'rejected_unbilled' &&
        (this.httpStatus === null || this.errorClass === null)
      ) {
        throw new FactError('rejected_unbilled needs http_status and error_class');
      }
    } else if (this.kind === 'reservation_settled') {
      if (this.attempts === null || this.tags === null) {
        throw new FactError('reservation_settled needs attempts and tags');
      }
    } else if (this.kind === 'reservation_released') {
      if (this.evidence === null) {
        throw new FactError('reservation_released needs spool evidence');
      }
    } else if (this.kind === 'lease_debit') {
      if (this.leaseId === null || !isUuidV7(this.leaseId)) {
        throw new FactError('lease_id must be a UUIDv7');
      }
      this.requireLeaseSeq(1);
      this.validateOfflineCall();
    } else if (this.kind === 'unenforced_call') {
      if (this.activationId === null || !isUuidV7(this.activationId)) {
        throw new FactError('activation_id must be a UUIDv7');
      }
      this.validateOfflineCall();
    } else if (this.kind === 'lease_returned') {
      this.requireLeaseSeq(0);
      if (this.returnKey === null || !RETURN_KEY_RE.test(this.returnKey)) {
        throw new FactError('return_key must be 64 lowercase hexadecimal characters');
      }
    }
  }

  private requireLeaseSeq(low: number): void {
    if (this.leaseSeq === null || !Number.isSafeInteger(this.leaseSeq) || this.leaseSeq < low) {
      throw new FactError(`lease_seq must be an integer of at least ${low}`);
    }
  }

  private validateOfflineCall(): void {
    const { call, tags } = this;
    if (tags === null || Object.keys(tags).length > MAX_TAGS) {
      throw new FactError(`tags must be a mapping of at most ${MAX_TAGS} entries`);
    }
    if (call === null) throw new FactError(`${this.kind} needs the call it describes`);
    if (!isUuid(call.logicalCallId)) throw new FactError('logical_call_id must be a UUID');
    if (!['verified', 'provisional', 'partial'].includes(call.boundQuality)) {
      throw new FactError('bound_quality must be verified, provisional or partial');
    }
    if (typeof call.boundNano !== 'bigint' || call.boundNano < 1n || call.boundNano > MAX_BOUND_NANO) {
      throw new FactError(`bound_nano must be a bigint in [1, ${MAX_BOUND_NANO}]`);
    }
    if (
      !Number.isInteger(call.leaseSeconds) ||
      call.leaseSeconds < 1 ||
      call.leaseSeconds > MAX_LEASE_SECONDS
    ) {
      throw new FactError(`lease_seconds must be in [1, ${MAX_LEASE_SECONDS}]`);
    }
    for (const name of ['provider', 'api', 'model'] as const) {
      if (typeof call[name] !== 'string' || call[name].length === 0 || characters(call[name]) > MAX_NAME_LENGTH) {
        throw new FactError(`${name} must be a non-empty string of at most ${MAX_NAME_LENGTH} characters`);
      }
    }
  }

  toJsonDict(): Record<string, unknown> {
    const extended = this.report !== null || this.call?.measurement !== undefined;
    const body: Record<string, unknown> = {
      v: extended ? REPORTED_SCHEMA_VERSION : SCHEMA_VERSION,
      event_id: this.eventId,
      instance_id: this.instanceId,
      local_seq: this.localSeq,
      sequence: this.sequence,
      reservation_id: this.reservationId,
      occurred_at: formatIsoTimestamp(this.occurredAt),
      kind: this.kind,
    };
    if (this.attemptNo !== null) body.attempt_no = this.attemptNo;
    if (this.intentId !== null) body.intent_id = this.intentId;
    if (this.outcome !== null) body.outcome = this.outcome;
    if (this.httpStatus !== null) body.http_status = this.httpStatus;
    if (this.providerRequestId !== null) body.provider_request_id = this.providerRequestId;
    if (this.errorClass !== null) body.error_class = this.errorClass;
    if (this.attempts !== null) body.attempts = this.attempts;
    if (this.usage !== null) body.usage = this.usage.toJsonDict();
    if (this.report !== null) body.report = reportToJson(this.report.report, this.report);
    if (this.tags !== null) body.tags = { ...this.tags };
    if (this.evidence !== null) {
      body.evidence = {
        spool_instance_id: this.evidence.spoolInstanceId,
        highest_local_seq: this.evidence.highestLocalSeq,
        integrity_ok: this.evidence.integrityOk,
        gap_free: this.evidence.gapFree,
      };
    }
    if (this.call !== null) {
      body.call = {
        logical_call_id: this.call.logicalCallId.toLowerCase(),
        bound_nano: this.call.boundNano,
        bound_quality: this.call.boundQuality,
        provider: this.call.provider,
        api: this.call.api,
        model: this.call.model,
        lease_seconds: this.call.leaseSeconds,
        ...(this.call.measurement === undefined
          ? {}
          : {
              measurement: measurementToJson(this.call.measurement),
              envelope_id: this.call.envelopeId,
            }),
      };
    }
    if (this.leaseId !== null) body.lease_id = this.leaseId;
    if (this.activationId !== null) body.activation_id = this.activationId;
    if (this.leaseSeq !== null) body.lease_seq = this.leaseSeq;
    if (this.returnKey !== null) body.return_key = this.returnKey;
    return body;
  }

  canonicalJson(): string {
    return canonicalJson(this.toJsonDict());
  }

  payloadHash(): string {
    return createHash('sha256').update(this.canonicalJson(), 'utf8').digest('hex');
  }
}

/** Python sorts keys by code point; the default JavaScript order is by UTF-16 code unit. */
function byCodePoint(a: string, b: string): number {
  return Buffer.compare(Buffer.from(a, 'utf8'), Buffer.from(b, 'utf8'));
}

export function canonicalJson(value: unknown): string {
  if (value === null) {
    return 'null';
  }
  if (typeof value === 'bigint') {
    return value.toString();
  }
  if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'string') {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalJson(item)).join(',')}]`;
  }
  if (isRecord(value)) {
    const keys = Object.keys(value)
      .filter((key) => value[key] !== undefined)
      .sort(byCodePoint);
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(',')}}`;
  }
  throw new TypeError(`cannot canonicalize ${typeof value}`);
}

/** What admission may see of a request, and whether it must be fully bounded. */
export interface MeasuredCall {
  /** One per provider request. Several only for a provider batch. */
  readonly measurements: readonly RequestMeasurement[];
  /** Refuse the call unless every billable dimension has a verified bound. */
  readonly strict: boolean;
}

export interface BoundInit {
  readonly provider: string;
  readonly api: string;
  readonly model: string;
  /** Required unless `measured` lets the server compute it. */
  readonly holdNano?: bigint;
  readonly quality?: BoundQuality;
  readonly reasons?: readonly string[];
  readonly requested?: Conditions;
  readonly measured?: MeasuredCall;
}

const REQUESTED = new Set(['service_tier', 'speed', 'inference_geo']);
const NOT_PRICED =
  'only the server computes what this request can cost: use `await client.fetchQuote(...)` for the ' +
  'amount. A reservation does not need it';

/**
 * The maximum billable cost of one attempt: what admission reserves before dispatch.
 *
 * `client.quote()` measures a request; its amount is computed by the server when it is admitted,
 * or by `client.fetchQuote()`. `Bound.manual()` is an amount that you vouch for.
 */
export class Bound {
  readonly provider: string;
  readonly api: string;
  readonly model: string;
  readonly reasons: readonly string[];
  /** Price-relevant request parameters, recorded with the usage. */
  readonly requested: Conditions;
  /** What the server computes the bound from. Null: `holdNano` is reserved as it is. */
  readonly measured: MeasuredCall | null;
  private readonly amount: { readonly nano: bigint; readonly quality: BoundQuality } | null;

  constructor(init: BoundInit) {
    const { holdNano, measured = null } = init;
    if (holdNano === undefined && measured !== null) {
      this.amount = null;
    } else if (typeof holdNano !== 'bigint' || holdNano < 1n || holdNano > MAX_BOUND_NANO) {
      throw new RangeError(`holdNano must be a bigint in [1, ${MAX_BOUND_NANO}]`);
    } else {
      this.amount = { nano: holdNano, quality: init.quality ?? 'provisional' };
    }
    for (const [name, value] of Object.entries(init.requested ?? {})) {
      if (!REQUESTED.has(name) || !isIdentifier(value)) {
        throw new RangeError(`requested accepts ${[...REQUESTED].join(', ')} with short identifiers`);
      }
    }
    this.provider = init.provider;
    this.api = init.api;
    this.model = init.model;
    this.reasons = [...(init.reasons ?? [])];
    this.requested = { ...(init.requested ?? {}) };
    this.measured = measured;
  }

  /** The largest cost of one attempt. Throws for a bound that only the server can compute. */
  get holdNano(): bigint {
    return this.known().nano;
  }

  get quality(): BoundQuality {
    return this.known().quality;
  }

  /** Whether `holdNano` and `quality` are known in this process. */
  get priced(): boolean {
    return this.amount !== null;
  }

  private known(): { readonly nano: bigint; readonly quality: BoundQuality } {
    if (this.amount === null) throw new UsageError(NOT_PRICED);
    return this.amount;
  }

  static manual(params: {
    readonly nano: bigint;
    readonly provider: string;
    readonly api: string;
    readonly model: string;
    readonly reason?: string;
  }): Bound {
    return new Bound({
      provider: params.provider,
      api: params.api,
      model: params.model,
      holdNano: params.nano,
      quality: 'provisional',
      reasons: [params.reason ?? 'manual bound'],
    });
  }

  /** A measured request whose amount only the server can compute. */
  static of(call: MeasuredCall): Bound {
    const { provider, api, model, requested } = call.measurements[0]!;
    return new Bound({ provider, api, model, requested, measured: call });
  }
}

export interface AdmissionRequestInit {
  readonly reservationId: string;
  readonly logicalCallId: string;
  readonly tags: Readonly<Record<string, string>>;
  /** The caller's own bound. A measured request has none. */
  readonly boundNano?: bigint | null;
  readonly boundQuality?: BoundQuality | null;
  readonly measured?: MeasuredCall | null;
  /** Also ask for what the bound is computed from, to admit such calls from a client lease. */
  readonly rates?: boolean;
  readonly provider: string;
  readonly api: string;
  readonly model: string;
  readonly leaseSeconds: number;
  readonly customer?: string | null;
}

export class AdmissionRequest {
  readonly reservationId: string;
  readonly logicalCallId: string;
  readonly tags: Conditions;
  readonly boundNano: bigint | null;
  readonly boundQuality: BoundQuality | null;
  readonly measured: MeasuredCall | null;
  readonly rates: boolean;
  readonly provider: string;
  readonly api: string;
  readonly model: string;
  readonly leaseSeconds: number;
  readonly customer: string | null;

  constructor(init: AdmissionRequestInit) {
    if (!isUuidV7(init.reservationId)) {
      throw new RangeError(`reservation_id must be a UUIDv7, got ${JSON.stringify(init.reservationId)}`);
    }
    const measured = init.measured ?? null;
    if (
      measured === null &&
      (typeof init.boundNano !== 'bigint' || init.boundNano < 1n || init.boundNano > MAX_BOUND_NANO)
    ) {
      throw new RangeError(`bound_nano must be in [1, ${MAX_BOUND_NANO}]`);
    }
    if (!Number.isInteger(init.leaseSeconds) || init.leaseSeconds < 1 || init.leaseSeconds > MAX_LEASE_SECONDS) {
      throw new RangeError(`lease_seconds must be in [1, ${MAX_LEASE_SECONDS}]`);
    }
    const tags: Record<string, string> = {};
    const entries = Object.entries(init.tags);
    if (entries.length > MAX_TAGS) {
      throw new RangeError(`tags must be a mapping of at most ${MAX_TAGS} entries`);
    }
    for (const [key, value] of entries) {
      for (const item of [key, value]) {
        if (typeof item !== 'string' || item.length === 0 || characters(item) > MAX_TAG_LENGTH) {
          throw new RangeError(
            `tag keys and values must be non-empty strings of at most ${MAX_TAG_LENGTH} characters`,
          );
        }
      }
      if (value === '*') {
        throw new RangeError("'*' is reserved for template selectors");
      }
      tags[key] = value;
    }
    if (init.customer !== undefined && init.customer !== null) {
      if (typeof init.customer !== 'string' || init.customer.length === 0 || characters(init.customer) > MAX_TAG_LENGTH) {
        throw new RangeError('customer must be a non-empty identifier of at most 128 characters');
      }
      if (tags['customer'] !== undefined && tags['customer'] !== init.customer) {
        throw new RangeError('customer identity conflicts with the customer tag');
      }
      tags['customer'] = init.customer;
    }
    this.reservationId = init.reservationId;
    this.logicalCallId = init.logicalCallId;
    this.tags = Object.fromEntries(Object.keys(tags).sort().map((key) => [key, tags[key]!]));
    this.boundNano = init.boundNano ?? null;
    this.boundQuality = init.boundQuality ?? null;
    this.measured = measured;
    this.rates = init.rates ?? false;
    this.provider = init.provider;
    this.api = init.api;
    this.model = init.model;
    this.leaseSeconds = init.leaseSeconds;
    this.customer = init.customer ?? null;
  }

  toBody(): Record<string, unknown> {
    const body: Record<string, unknown> = {
      reservation_id: this.reservationId,
      logical_call_id: this.logicalCallId,
      tags: { ...this.tags },
      provider: this.provider,
      api: this.api,
      model: this.model,
      lease_seconds: this.leaseSeconds,
    };
    if (this.measured === null) {
      body.bound_nano = this.boundNano;
      body.bound_quality = this.boundQuality;
    } else {
      body.measurements = this.measured.measurements.map(measurementToJson);
      if (this.measured.strict) body.require_verified = true;
      if (this.rates) body.envelope = true;
    }
    if (this.customer !== null) {
      body.customer = this.customer;
    }
    return body;
  }
}

export interface AdmissionResult {
  readonly reservationId: string;
  readonly decision: 'admitted' | 'denied';
  readonly state: string;
  readonly holdNano: bigint;
  readonly deadline: Date | null;
  readonly deniedNode: string | null;
  readonly deniedReason: string | null;
  readonly replay: boolean;
  /** For a measured request: the bound of one attempt, as the server computed it. */
  readonly boundNano: bigint | null;
  readonly boundQuality: BoundQuality | null;
  readonly reasons: readonly string[];
  /** What the bound was computed from, if it was asked for. */
  readonly rates: unknown;
}

export interface TopUpRequest {
  readonly reservationId: string;
  readonly topupId: string;
  readonly amountNano: bigint;
}

export function parseQuality(value: unknown): BoundQuality {
  if (value !== 'verified' && value !== 'provisional' && value !== 'partial') {
    throw new RangeError('invalid bound quality');
  }
  return value;
}

export function parseReasons(value: unknown): string[] {
  return Array.isArray(value) ? value.map(String) : [];
}

export function parseAdmissionResult(data: Record<string, unknown>): AdmissionResult {
  const decision = data['decision'];
  if (decision !== 'admitted' && decision !== 'denied') {
    throw new RangeError(`invalid admission decision ${JSON.stringify(decision)}`);
  }
  const deadlineValue = data['deadline'];
  const deadline =
    typeof deadlineValue === 'string'
      ? new Date(deadlineValue)
      : deadlineValue === null || deadlineValue === undefined
        ? null
        : (() => {
            throw new RangeError('deadline must be an ISO-8601 string or null');
          })();
  const priced = data['bound_nano'] !== null && data['bound_nano'] !== undefined;
  return {
    reservationId: String(data['reservation_id']),
    decision,
    state: String(data['state']),
    holdNano: toBigIntLossless(data['hold_nano'], 'hold_nano'),
    deadline,
    deniedNode:
      data['denied_node'] === null || data['denied_node'] === undefined
        ? null
        : String(data['denied_node']),
    deniedReason:
      data['denied_reason'] === null || data['denied_reason'] === undefined
        ? null
        : String(data['denied_reason']),
    replay: Boolean(data['replay'] ?? false),
    boundNano: priced ? toBigIntLossless(data['bound_nano'], 'bound_nano') : null,
    boundQuality: priced ? parseQuality(data['bound_quality']) : null,
    reasons: parseReasons(data['reasons']),
    rates: data['rates'] ?? null,
  };
}
