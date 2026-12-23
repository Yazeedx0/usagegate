import {
  AdmissionRejected,
  IncompatibleServer,
  UsageGateError,
  UnboundedAdmission,
} from './errors.js';
import {
  parseAdmissionResult,
  parseQuality,
  parseReasons,
  type AdmissionRequest,
  type AdmissionResult,
  type BoundQuality,
  type TopUpRequest,
} from './contracts.js';
import { isRecord, parseJsonLossless, requireRecord } from './json.js';
import {
  MEASUREMENT_VERSION,
  measurementToJson,
  type RequestMeasurement,
} from './measurement.js';
import { stringifyJsonLossless, toBigIntLossless } from './money.js';
import { REPORT_VERSION } from './report.js';

const RETRY_STATUSES = new Set([429, 502, 503, 504]);
const FIRST_DELAY_MS = 50;
const MAX_DELAY_MS = 1000;

/** The admission API did not answer within the timeout. The request may have committed. */
export class AdmissionUnknown extends UsageGateError {
  override name = 'AdmissionUnknown';

  constructor(detail: string) {
    super(detail, 'admission_unknown');
  }
}

export interface AdmissionSettings {
  readonly serverUrl: string;
  readonly apiKey: string;
  /** Total time spent re-sending one admission before its outcome counts as unknown. */
  readonly timeoutMs: number;
  /** Per-request HTTP timeout. */
  readonly requestTimeoutMs: number;
  readonly transport: typeof fetch;
}

/** The newest version of a contract that the server reads; 0 if it does not say so. */
function versionRead(headers: Headers, contract: string): number {
  for (const entry of (headers.get('usagegate-contracts') ?? '').split(',')) {
    const [name, version = ''] = entry.trim().split('=');
    if (name === contract && /^\d{1,9}$/.test(version)) return Number(version);
  }
  return 0;
}

/** Whether the server interprets reported usage. An older one would refuse the whole spool. */
export function readsReports(headers: Headers): boolean {
  return versionRead(headers, 'report') >= REPORT_VERSION;
}

/** The bound that admission would reserve now for one attempt. */
export interface QuoteAnswer {
  readonly boundNano: bigint;
  readonly quality: BoundQuality;
  readonly reasons: readonly string[];
}

function parseErrorBody(text: string): { code: string; message: string; reasons: string[] } {
  try {
    const parsed = parseJsonLossless(text);
    if (isRecord(parsed)) {
      const error = parsed['error'];
      if (isRecord(error)) {
        return {
          code: typeof error['code'] === 'string' ? error['code'] : 'error',
          message: typeof error['message'] === 'string' ? error['message'] : '',
          reasons: parseReasons(error['reasons']),
        };
      }
    }
  } catch {
    // fall through to generic
  }
  return { code: 'error', message: '', reasons: [] };
}

/** Why the server refused, for a request that was measured or for any other one. */
function refusal(response: Response, text: string, measured: boolean): UsageGateError {
  const { code, message, reasons } = parseErrorBody(text);
  const detail = message || response.statusText;
  if (measured && (response.status === 404 || response.status === 422)) {
    const outdated = versionRead(response.headers, 'measurement') < MEASUREMENT_VERSION;
    if (outdated || code === 'unsupported_contract') return new IncompatibleServer('measurement');
    if (code === 'unbounded_request') {
      return new UnboundedAdmission(response.status, code, detail, reasons);
    }
  }
  return new AdmissionRejected(response.status, code, detail);
}

/** Jitter keeps the callers of one hot budget from retrying in lockstep. */
function retryDelayMs(attempt: number, response: Response | null): number {
  if (response !== null) {
    const hint = response.headers.get('retry-after') ?? '';
    if (/^\d+$/.test(hint)) {
      return Math.min(Number(hint) * 1000, MAX_DELAY_MS) * (1 + Math.random() * 0.25);
    }
  }
  return Math.min(FIRST_DELAY_MS * 2 ** attempt, MAX_DELAY_MS) * (0.5 + Math.random() * 0.5);
}

function abortReason(signal: AbortSignal): unknown {
  const reason = signal.reason;
  return reason === undefined
    ? new DOMException('This operation was aborted', 'AbortError')
    : reason;
}

async function sleepAbortable(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) throw abortReason(signal);
  await new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = (): void => {
      clearTimeout(timer);
      reject(abortReason(signal!));
    };
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

async function fetchWithTimeout(
  transport: typeof fetch,
  url: string,
  init: RequestInit,
  requestTimeoutMs: number,
  callerSignal?: AbortSignal,
): Promise<{ readonly response: Response; readonly text: string }> {
  const controller = new AbortController();
  const onCallerAbort = (): void => controller.abort(callerSignal?.reason);
  if (callerSignal !== undefined) {
    if (callerSignal.aborted) {
      throw abortReason(callerSignal);
    }
    callerSignal.addEventListener('abort', onCallerAbort, { once: true });
  }
  const timer = setTimeout(() => controller.abort(new DOMException('Request timed out', 'TimeoutError')), requestTimeoutMs);
  try {
    const response = await transport(url, { ...init, signal: controller.signal });
    return { response, text: await response.text() };
  } catch (error) {
    if (callerSignal?.aborted) {
      throw abortReason(callerSignal);
    }
    throw error;
  } finally {
    clearTimeout(timer);
    callerSignal?.removeEventListener('abort', onCallerAbort);
  }
}

export class AdmissionClient {
  private readonly settings: AdmissionSettings;
  private readonly onAnswer: (headers: Headers) => void;

  /** `onAnswer` learns from the headers of every successful answer what the server supports. */
  constructor(
    settings: AdmissionSettings,
    onAnswer: (headers: Headers) => void = () => undefined,
  ) {
    this.settings = settings;
    this.onAnswer = onAnswer;
  }

  private headers(): Record<string, string> {
    return {
      Authorization: `Bearer ${this.settings.apiKey}`,
      'Content-Type': 'application/json',
    };
  }

  private async post<T>(
    path: string,
    body: Record<string, unknown>,
    parse: (answer: Record<string, unknown>) => T,
    options: { readonly measured?: boolean; readonly signal?: AbortSignal | undefined } = {},
  ): Promise<T> {
    const { measured = false, signal } = options;
    const giveUp = performance.now() + this.settings.timeoutMs;
    let attempt = 0;
    const bodyText = stringifyJsonLossless(body);
    for (;;) {
      let answer: Awaited<ReturnType<typeof fetchWithTimeout>> | null = null;
      try {
        answer = await fetchWithTimeout(
          this.settings.transport,
          `${this.settings.serverUrl.replace(/\/+$/, '')}${path}`,
          {
            method: 'POST',
            headers: this.headers(),
            body: bodyText,
          },
          this.settings.requestTimeoutMs,
          signal,
        );
      } catch (error) {
        if (signal?.aborted) {
          throw abortReason(signal);
        }
      }
      if (answer !== null) {
        const { response, text } = answer;
        if (response.status === 200) {
          this.onAnswer(response.headers);
          let parsed: unknown;
          try {
            parsed = parseJsonLossless(text);
          } catch (error) {
            throw new AdmissionRejected(
              200,
              'invalid_response',
              `admission response was not valid JSON: ${String(error)}`,
            );
          }
          try {
            return parse(requireRecord(parsed, 'admission response'));
          } catch (error) {
            throw new AdmissionRejected(
              200,
              'invalid_response',
              `admission response was malformed: ${error instanceof Error ? error.message : String(error)}`,
            );
          }
        }
        if (!RETRY_STATUSES.has(response.status)) throw refusal(response, text, measured);
      }
      const delay = retryDelayMs(attempt, answer?.response ?? null);
      if (performance.now() + delay >= giveUp) {
        throw new AdmissionUnknown(`no decision for ${path}`);
      }
      await sleepAbortable(delay, signal);
      attempt += 1;
    }
  }

  admit(request: AdmissionRequest, signal?: AbortSignal): Promise<AdmissionResult> {
    const measured = request.measured !== null;
    return this.post('/v1/admissions', request.toBody(), parseAdmissionResult, { measured, signal });
  }

  /** Reserves nothing. No guarded call needs it. */
  quote(measurement: RequestMeasurement, signal?: AbortSignal): Promise<QuoteAnswer> {
    const { provider, api, model } = measurement;
    return this.post(
      '/v1/quotes',
      { provider, api, model, measurement: measurementToJson(measurement) },
      (answer) => ({
        boundNano: toBigIntLossless(answer['bound_nano'], 'bound_nano'),
        quality: parseQuality(answer['bound_quality']),
        reasons: parseReasons(answer['reasons']),
      }),
      { measured: true, signal },
    );
  }

  topUp(request: TopUpRequest, signal?: AbortSignal): Promise<AdmissionResult> {
    return this.post(
      `/v1/admissions/${request.reservationId}/topups`,
      { topup_id: request.topupId, amount_nano: request.amountNano },
      parseAdmissionResult,
      { signal },
    );
  }

  extend(reservationId: string, seconds: number, signal?: AbortSignal): Promise<AdmissionResult> {
    const path = `/v1/admissions/${reservationId}/extend`;
    return this.post(path, { seconds }, parseAdmissionResult, { signal });
  }
}
