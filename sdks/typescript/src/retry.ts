/**
 * UsageGate-owned retry profiles for the official TypeScript provider SDKs.
 *
 * Profiles reproduce the retry decisions of the pinned SDK versions on the wire. The SDKs'
 * own retries are disabled per request, so every attempt gets its own admission and durable
 * intent (FINANCIAL_INVARIANTS R7).
 *
 * Derived from:
 *   openai 7.80.0          client.js shouldRetry / retryRequest / calculateDefaultRetryTimeoutMillis
 *   @anthropic-ai/sdk 1.23.0 client.js shouldRetry / retryRequest / calculateDefaultRetryTimeoutMillis
 *   @google/genai 3.12.0   apiCall p-retry configuration (only when retryOptions is set)
 *
 * Delays are latency in seconds (floats), never money.
 */

export interface Failure {
  readonly status: number | null;
  readonly headers: Readonly<Record<string, string>>;
  readonly transport: boolean;
  readonly transient?: boolean;
}

export type RetrySample = () => number;

export interface RetryProfile {
  readonly name: string;
  shouldRetry(failure: Failure): boolean;
  delay(retriesTaken: number, failure: Failure, sample: number): number;
}

export const INITIAL_RETRY_DELAY = 0.5;
export const MAX_RETRY_DELAY = 8.0;
export const OPENAI_MAX_RETRY_AFTER_MS = 60_000;
export const ANTHROPIC_MAX_SLEEP_MS = 2 ** 31 - 1;
export const STAINLESS_RETRY_STATUSES = new Set([408, 409, 429]);
export const GENAI_RETRY_STATUSES = [408, 429, 500, 502, 503, 504, 529] as const;
export const MAX_ATTEMPTS = 1000;

function httpDateDelayMs(value: string | undefined, now: () => number): number | null {
  if (value === undefined) return null;
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) return null;
  return parsed - now();
}

function backoff(retriesTaken: number, sample: number): number {
  const exponent = Math.min(retriesTaken, 1000);
  const base = Math.min(INITIAL_RETRY_DELAY * 2 ** exponent, MAX_RETRY_DELAY);
  return Math.max(base * (1 - 0.25 * sample), 0);
}

export class OpenAIProfile implements RetryProfile {
  readonly name = 'openai-js>=7.80.0';
  private readonly now: () => number;

  constructor(now: () => number = Date.now) {
    this.now = now;
  }

  /** Server-directed delay in milliseconds, or null when no valid header is present. */
  serverDelayMs(headers: Readonly<Record<string, string>>): number | null {
    const millisRaw = headers['retry-after-ms']?.trim();
    if (millisRaw !== undefined && millisRaw.length > 0) {
      const millis = /^0[box]/i.test(millisRaw) ? Number.NaN : Number(millisRaw);
      if (Number.isFinite(millis) && millis >= 0) {
        return millis;
      }
    }
    const secondsRaw = headers['retry-after']?.trim();
    if (secondsRaw !== undefined && secondsRaw.length > 0) {
      const seconds = /^0[box]/i.test(secondsRaw) ? Number.NaN : Number(secondsRaw);
      if (Number.isFinite(seconds)) {
        return seconds * 1000;
      }
      if (Number.isNaN(Number.parseFloat(secondsRaw))) {
        const fromDate = httpDateDelayMs(secondsRaw, this.now);
        if (fromDate !== null) return fromDate;
      }
    }
    return httpDateDelayMs(headers['retry-after'], this.now);
  }

  shouldRetry(failure: Failure): boolean {
    const should = failure.headers['x-should-retry'];
    if (should === 'false') return false;
    if (failure.status === null) {
      return failure.transport;
    }
    if (should === 'true') return true;
    return (
      STAINLESS_RETRY_STATUSES.has(failure.status) || failure.status >= 500
    );
  }

  delay(retriesTaken: number, failure: Failure, sample: number): number {
    const serverMs = this.serverDelayMs(failure.headers);
    if (serverMs !== null && Number.isFinite(serverMs) && serverMs >= 0 && serverMs <= OPENAI_MAX_RETRY_AFTER_MS) {
      return serverMs / 1000;
    }
    return backoff(retriesTaken, sample);
  }
}

export class AnthropicProfile implements RetryProfile {
  readonly name = 'anthropic-js>=1.23.0';
  private readonly now: () => number;

  constructor(now: () => number = Date.now) {
    this.now = now;
  }

  serverDelayMs(headers: Readonly<Record<string, string>>): number | null {
    const millisRaw = headers['retry-after-ms'];
    if (millisRaw !== undefined) {
      const millis = Number.parseFloat(millisRaw);
      if (!Number.isNaN(millis)) return millis;
    }
    const secondsRaw = headers['retry-after'];
    if (secondsRaw !== undefined) {
      const seconds = Number.parseFloat(secondsRaw);
      if (!Number.isNaN(seconds)) return seconds * 1000;
      return httpDateDelayMs(secondsRaw, this.now);
    }
    return null;
  }

  shouldRetry(failure: Failure): boolean {
    const should = failure.headers['x-should-retry'];
    if (failure.status === null) {
      return failure.transport && should !== 'false';
    }
    if (should === 'true') return true;
    if (should === 'false') return false;
    return STAINLESS_RETRY_STATUSES.has(failure.status) || failure.status >= 500;
  }

  delay(retriesTaken: number, failure: Failure, sample: number): number {
    const serverMs = this.serverDelayMs(failure.headers);
    if (serverMs !== null && serverMs > 0 && serverMs <= ANTHROPIC_MAX_SLEEP_MS) {
      return serverMs / 1000;
    }
    return backoff(retriesTaken, sample);
  }
}

export class GenaiProfile implements RetryProfile {
  readonly name = 'google-genai-js>=3.12.0';
  readonly statuses: readonly number[];
  readonly initialDelay: number;
  readonly maxDelay: number;
  readonly expBase: number;
  readonly jitter: number;

  constructor(options: {
    readonly statuses?: readonly number[];
    readonly initialDelay?: number;
    readonly maxDelay?: number;
    readonly expBase?: number;
    readonly jitter?: number;
  } = {}) {
    this.statuses = options.statuses ?? GENAI_RETRY_STATUSES;
    this.initialDelay = options.initialDelay ?? 1.0;
    this.maxDelay = options.maxDelay ?? 60.0;
    this.expBase = options.expBase ?? 2.0;
    this.jitter = options.jitter ?? 1.0;
  }

  shouldRetry(failure: Failure): boolean {
    return Boolean(failure.transient) || (failure.status !== null && this.statuses.includes(failure.status));
  }

  delay(retriesTaken: number, _failure: Failure, sample: number): number {
    // p-retry computes minTimeout * factor^attempt, capped at maxTimeout, then randomizes
    // by up to ±25% when randomize is enabled (jitter > 0).
    let base = this.initialDelay * this.expBase ** retriesTaken;
    if (!Number.isFinite(base)) base = this.maxDelay;
    base = Math.min(base, this.maxDelay);
    if (this.jitter > 0) {
      return base * (1 - 0.25 * sample);
    }
    return base;
  }
}

export class NoRetryProfile implements RetryProfile {
  readonly name = 'no-retry';

  shouldRetry(_failure: Failure): boolean {
    return false;
  }

  delay(_retriesTaken: number, _failure: Failure, _sample: number): number {
    return 0;
  }
}

export const OPENAI_RETRY = new OpenAIProfile();
export const ANTHROPIC_RETRY = new AnthropicProfile();
export const NO_RETRY = new NoRetryProfile();

export function lowerHeaders(headers: Headers | Readonly<Record<string, string | undefined>> | null | undefined): Record<string, string> {
  const result: Record<string, string> = {};
  if (headers === null || headers === undefined) return result;
  if (typeof Headers !== 'undefined' && headers instanceof Headers) {
    headers.forEach((value, key) => {
      result[key.toLowerCase()] = value;
    });
    return result;
  }
  for (const [key, value] of Object.entries(headers)) {
    if (value !== undefined) result[key.toLowerCase()] = String(value);
  }
  return result;
}

export function requireMaxRetries(value: unknown): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0 || value >= MAX_ATTEMPTS) {
    throw new RangeError(`max_retries must be an int in [0, ${MAX_ATTEMPTS - 1}], got ${String(value)}`);
  }
  return value;
}
