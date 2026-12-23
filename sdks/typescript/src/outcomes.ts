import type { AttemptOutcome } from './contracts.js';
import type { Failure } from './retry.js';
import { lowerHeaders } from './retry.js';
import { isRecord } from './json.js';
import { isIdentifier } from './measurement.js';

/** Metadata of one failed attempt. Never carries prompt, completion or message text. */
export interface AttemptFailure {
  readonly failure: Failure;
  readonly preConnect: boolean;
  readonly completeResponse: boolean;
  readonly errorType: string;
  readonly requestId: string | null;
}

const PRE_CONNECT_CODES = new Set([
  'ECONNREFUSED',
  'ENOTFOUND',
  'EAI_AGAIN',
  'EHOSTUNREACH',
  'ENETUNREACH',
  'UND_ERR_CONNECT_TIMEOUT',
  'UND_ERR_POOL_TIMEOUT',
  'UND_ERR_CONNECT',
  'ConnectionRefused',
  'ConnectionRefusedError',
]);
const TRANSPORT_NAMES = new Set([
  'APIConnectionError',
  'APIConnectionTimeoutError',
  'APIUserAbortError',
  'AbortError',
  'TimeoutError',
  'FetchError',
  'HeadersTimeoutError',
  'BodyTimeoutError',
  'ConnectTimeoutError',
  'SocketError',
  'TypeError',
]);
const TRANSIENT_NAMES = new Set([
  'APIConnectionTimeoutError',
  'TimeoutError',
  'HeadersTimeoutError',
  'BodyTimeoutError',
  'ConnectTimeoutError',
]);
const MAX_CHAIN = 16;

function chain(error: unknown): unknown[] {
  const seen: unknown[] = [];
  let current: unknown = error;
  while (current !== undefined && current !== null && seen.length < MAX_CHAIN && !seen.includes(current)) {
    seen.push(current);
    if (typeof current === 'object') {
      const record = current as { cause?: unknown; context?: unknown };
      current = record.cause ?? record.context;
    } else {
      break;
    }
  }
  return seen;
}

function errorName(error: unknown): string {
  if (error instanceof Error) return error.name;
  if (typeof error === 'object' && error !== null) {
    const name = (error as { name?: unknown }).name;
    if (typeof name === 'string') return name;
    const ctor = (error as { constructor?: { name?: string } }).constructor;
    if (ctor?.name) return ctor.name;
  }
  return typeof error;
}

function errorCode(error: unknown): string | null {
  if (typeof error !== 'object' || error === null) return null;
  const record = error as { code?: unknown; errno?: unknown };
  if (typeof record.code === 'string') return record.code;
  if (typeof record.errno === 'string') return record.errno;
  return null;
}

function statusOf(error: unknown): number | null {
  if (typeof error !== 'object' || error === null) return null;
  const record = error as { status?: unknown; statusCode?: unknown; code?: unknown };
  const candidates = [record.status, record.statusCode];
  for (const candidate of candidates) {
    if (typeof candidate === 'number' && Number.isInteger(candidate) && candidate >= 100 && candidate <= 599) {
      return candidate;
    }
  }
  if (typeof record.code === 'number' && Number.isInteger(record.code) && record.code >= 100 && record.code <= 599) {
    return record.code;
  }
  return null;
}

function responseOf(error: unknown): unknown {
  if (typeof error !== 'object' || error === null) return null;
  const record = error as { response?: unknown };
  return record.response ?? null;
}

function providerErrorType(error: unknown): string {
  if (typeof error === 'object' && error !== null) {
    const record = error as { error?: unknown; body?: unknown; type?: unknown; errorCode?: unknown; status?: unknown };
    const kinds: unknown[] = [];
    for (const source of [record.body, record.error]) {
      if (isRecord(source)) {
        const nested = source['error'];
        const candidate = isRecord(nested) ? nested : source;
        kinds.push(candidate['type'], candidate['code'], candidate['status']);
      }
    }
    // Anything longer than an identifier could quote the request.
    const kind = [...kinds, record.type, record.errorCode, record.status].find(isIdentifier);
    if (kind !== undefined) return kind;
  }
  return errorName(error);
}

function requestIdOf(error: unknown, headers: Record<string, string>): string | null {
  if (typeof error === 'object' && error !== null) {
    const record = error as { requestID?: unknown; request_id?: unknown; requestId?: unknown };
    for (const value of [record.requestID, record.request_id, record.requestId]) {
      if (typeof value === 'string' && value.length > 0) return value;
    }
  }
  return headers['x-request-id'] ?? headers['request-id'] ?? null;
}

/** Classify a provider SDK exception without inspecting prompt or response content. */
export function inspectException(error: unknown): AttemptFailure {
  const status = statusOf(error);
  const response = responseOf(error);
  let headers: Record<string, string> = {};
  if (typeof error === 'object' && error !== null) {
    const rawHeaders = (error as { headers?: unknown }).headers;
    if (rawHeaders !== null && rawHeaders !== undefined) {
      headers = lowerHeaders(rawHeaders as Headers | Record<string, string>);
    }
  }
  if (Object.keys(headers).length === 0 && response !== null && typeof response === 'object') {
    const rawHeaders = (response as { headers?: unknown }).headers;
    if (rawHeaders !== null && rawHeaders !== undefined) {
      headers = lowerHeaders(rawHeaders as Headers | Record<string, string>);
    }
  }
  const errorChain = chain(error);
  if (status !== null) {
    return {
      failure: { status, headers, transport: false },
      preConnect: false,
      completeResponse: true,
      errorType: providerErrorType(error),
      requestId: requestIdOf(error, headers),
    };
  }
  let preConnect = false;
  for (const item of errorChain) {
    const code = errorCode(item);
    if (code !== null && PRE_CONNECT_CODES.has(code)) {
      preConnect = true;
    }
  }
  const transport =
    preConnect ||
    errorChain.some((item) => {
      const name = errorName(item);
      const code = errorCode(item);
      return (
        TRANSPORT_NAMES.has(name) ||
        (code !== null &&
          (code.startsWith('UND_ERR') ||
            code.startsWith('ECONN') ||
            code.startsWith('ENOTFOUND') ||
            code.startsWith('ETIMEDOUT') ||
            code === 'EHOSTUNREACH' ||
            code === 'ENETUNREACH'))
      );
    });
  const transient =
    errorChain.some((item) => TRANSIENT_NAMES.has(errorName(item))) ||
    errorChain.some((item) => {
      const code = errorCode(item);
      return code === 'UND_ERR_CONNECT_TIMEOUT' || code === 'ETIMEDOUT' || code === 'ECONNREFUSED';
    });
  return {
    failure: { status: null, headers, transport, transient },
    preConnect,
    completeResponse: false,
    errorType: errorName(error),
    requestId: requestIdOf(error, headers),
  };
}

export interface NonBillableEntry {
  readonly provider: string;
  readonly api: string;
  readonly httpStatus: number;
  readonly errorType: string;
  readonly experimentIds: readonly string[];
  readonly verifiedAt: number;
  readonly expiresAt: number;
}

export class NonBillableRegistry {
  readonly entries: readonly NonBillableEntry[];

  constructor(entries: readonly NonBillableEntry[] = []) {
    this.entries = entries;
  }

  isNonBillable(
    provider: string,
    api: string,
    httpStatus: number,
    errorType: string,
    at: number,
  ): boolean {
    return this.entries.some(
      (entry) =>
        entry.provider === provider &&
        entry.api === api &&
        entry.httpStatus === httpStatus &&
        entry.errorType === errorType &&
        entry.verifiedAt <= at &&
        at < entry.expiresAt,
    );
  }
}

export function loadNonBillableRegistry(raw: {
  readonly entries?: readonly Record<string, unknown>[];
}): NonBillableRegistry {
  return new NonBillableRegistry(
    (raw.entries ?? []).map((entry) => ({
      provider: String(entry['provider']),
      api: String(entry['api']),
      httpStatus: Number(entry['http_status']),
      errorType: String(entry['error_type']),
      experimentIds: Array.isArray(entry['experiment_ids']) ? entry['experiment_ids'].map(String) : [],
      verifiedAt: Date.parse(String(entry['verified_at'])),
      expiresAt: Date.parse(String(entry['expires_at'])),
    })),
  );
}

export function classify(
  failure: AttemptFailure,
  params: {
    readonly provider: string;
    readonly api: string;
    readonly registry: NonBillableRegistry;
    readonly at: number;
  },
): AttemptOutcome {
  if (failure.preConnect) return 'not_dispatched';
  const status = failure.failure.status;
  if (
    failure.completeResponse &&
    status !== null &&
    params.registry.isNonBillable(
      params.provider,
      params.api,
      status,
      failure.errorType,
      params.at,
    )
  ) {
    return 'rejected_unbilled';
  }
  return 'uncertain';
}
