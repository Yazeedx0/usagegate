import { UsageGateError } from './errors.js';
import { parseJsonLossless } from './json.js';
import { stringifyJsonLossless } from './money.js';

export class ManagementApiError extends UsageGateError {
  override name = 'ManagementApiError';
  readonly status: number;
  readonly body: unknown;

  constructor(status: number, body: unknown, message: string) {
    super(message, 'management_api_error');
    this.status = status;
    this.body = body;
  }
}

export interface ManagementClientOptions {
  readonly serverUrl: string;
  readonly apiKey: string;
  readonly timeoutMs?: number;
  readonly transport?: typeof fetch;
}

export interface RequestOptions {
  readonly signal?: AbortSignal;
}

/** Typed helpers for customer plans, overrides, suspension, history and E2 evidence. */
export class ManagementClient {
  private readonly serverUrl: string;
  private readonly apiKey: string;
  private readonly timeoutMs: number;
  private readonly transport: typeof fetch;

  constructor(options: ManagementClientOptions) {
    if (!options.serverUrl) throw new Error('serverUrl is required');
    if (!options.apiKey) throw new Error('apiKey is required');
    this.serverUrl = options.serverUrl.replace(/\/+$/, '');
    this.apiKey = options.apiKey;
    this.timeoutMs = options.timeoutMs ?? 10_000;
    this.transport = options.transport ?? fetch;
  }

  private async call(
    method: string,
    path: string,
    options: {
      readonly body?: unknown;
      readonly params?: Readonly<Record<string, string | undefined>>;
      readonly signal?: AbortSignal;
      readonly timeoutMs?: number;
    } = {},
  ): Promise<unknown> {
    const url = new URL(`${this.serverUrl}${path}`);
    for (const [key, value] of Object.entries(options.params ?? {})) {
      if (value !== undefined) url.searchParams.set(key, value);
    }
    const controller = new AbortController();
    const onAbort = (): void => controller.abort(options.signal?.reason);
    if (options.signal !== undefined) {
      if (options.signal.aborted) throw options.signal.reason;
      options.signal.addEventListener('abort', onAbort, { once: true });
    }
    const timer = setTimeout(
      () => controller.abort(new DOMException('Request timed out', 'TimeoutError')),
      options.timeoutMs ?? this.timeoutMs,
    );
    try {
      const response = await this.transport(url.toString(), {
        method,
        headers: {
          Authorization: `Bearer ${this.apiKey}`,
          ...(options.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
        },
        ...(options.body !== undefined ? { body: stringifyJsonLossless(options.body) } : {}),
        signal: controller.signal,
      });
      const text = await response.text();
      let parsed: unknown = null;
      if (text.length > 0) {
        try {
          parsed = parseJsonLossless(text);
        } catch {
          parsed = text;
        }
      }
      if (!response.ok) {
        let message = `management API returned HTTP ${response.status}`;
        if (typeof parsed === 'object' && parsed !== null) {
          const record = parsed as Record<string, unknown>;
          const detail = record['detail'] ?? record['error'] ?? record['message'];
          if (typeof detail === 'string') message = detail;
        }
        throw new ManagementApiError(response.status, parsed, message);
      }
      return parsed;
    } finally {
      clearTimeout(timer);
      options.signal?.removeEventListener('abort', onAbort);
    }
  }

  private async numberCall(
    method: string,
    path: string,
    body?: unknown,
    signal?: AbortSignal,
  ): Promise<number> {
    const value = await this.call(method, path, { body, signal });
    if (typeof value !== 'number' || !Number.isInteger(value)) {
      throw new ManagementApiError(200, value, 'management API returned a non-integer version');
    }
    return value;
  }

  putPlan(plan: string, payload: Readonly<Record<string, unknown>>, options?: RequestOptions): Promise<number> {
    return this.numberCall('PUT', `/v1/manage/plans/${encodeURIComponent(plan)}`, payload, options?.signal);
  }

  putCustomer(
    externalId: string,
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<number> {
    return this.numberCall(
      'PUT',
      `/v1/manage/customers/${encodeURIComponent(externalId)}`,
      payload,
      options?.signal,
    );
  }

  /**
   * Convenience for suspending or reactivating a customer. Reads the current customer row to
   * preserve its plan, timezone and overrides and uses its current version for optimistic
   * concurrency; callers needing race semantics should call putCustomer() directly.
   */
  async setCustomerSuspended(
    externalId: string,
    suspended: boolean,
    reason: string,
    options?: RequestOptions,
  ): Promise<number> {
    if (!reason) throw new Error('reason is required for customer state changes');
    const detail = await this.customer(externalId, options);
    const record = (typeof detail === 'object' && detail !== null
      ? detail
      : {}) as Record<string, unknown>;
    const version = typeof record['version'] === 'number' ? record['version'] : 0;
    const plan = record['plan_id'] ?? record['plan'] ?? null;
    const timezone = record['timezone'];
    const overrides = record['overrides'] ?? {};
    const payload: Record<string, unknown> = {
      version,
      suspended,
      reason,
      overrides,
      ...(typeof plan === 'string' ? { plan } : {}),
      ...(typeof timezone === 'string' ? { timezone } : {}),
    };
    return this.putCustomer(externalId, payload, options);
  }

  suspendCustomer(externalId: string, reason: string, options?: RequestOptions): Promise<number> {
    return this.setCustomerSuspended(externalId, true, reason, options);
  }

  resumeCustomer(externalId: string, reason: string, options?: RequestOptions): Promise<number> {
    return this.setCustomerSuspended(externalId, false, reason, options);
  }

  async bulkCustomers(
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<Record<string, unknown>> {
    return (await this.call('POST', '/v1/manage/customers/bulk', {
      body: payload,
      // The server allows one bulk import 60 s; giving up earlier would hide its result.
      timeoutMs: Math.max(this.timeoutMs, 65_000),
      signal: options?.signal,
    })) as Record<string, unknown>;
  }

  customer(externalId: string, options?: RequestOptions): Promise<unknown> {
    return this.call('GET', `/v1/manage/customers/${encodeURIComponent(externalId)}`, {
      signal: options?.signal,
    });
  }

  customerUsage(
    externalId: string,
    params: { readonly start?: string; readonly end?: string } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this.call('GET', `/v1/manage/customers/${encodeURIComponent(externalId)}/usage`, {
      params: { start: params.start, end: params.end },
      signal: options?.signal,
    });
  }

  budgetHistory(node: string, options?: RequestOptions): Promise<unknown> {
    return this.call('GET', `/v1/manage/budgets/${encodeURIComponent(node)}/history`, {
      signal: options?.signal,
    });
  }

  estimate(
    reservationId: string,
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<string> {
    return this.call(
      'POST',
      `/v1/manage/reservations/${encodeURIComponent(reservationId)}/estimates`,
      { body: payload, signal: options?.signal },
    ).then((value) => String(value));
  }

  createBudget(
    node: string,
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<number> {
    return this.numberCall('POST', `/v1/manage/budgets/${encodeURIComponent(node)}`, payload, options?.signal);
  }

  updateBudget(
    node: string,
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<number> {
    return this.numberCall('PUT', `/v1/manage/budgets/${encodeURIComponent(node)}`, payload, options?.signal);
  }

  createProject(
    projectId: string,
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<number> {
    return this.numberCall(
      'POST',
      `/v1/manage/projects/${encodeURIComponent(projectId)}`,
      payload,
      options?.signal,
    );
  }

  list(
    resource: string,
    params: {
      readonly q?: string;
      readonly limit?: number;
      readonly offset?: number;
      readonly order?: 'asc' | 'desc';
    } = {},
    options?: RequestOptions,
  ): Promise<unknown> {
    return this.call('GET', `/v1/manage/${encodeURIComponent(resource)}`, {
      params: {
        q: params.q,
        limit: params.limit?.toString(),
        offset: params.offset?.toString(),
        order: params.order,
      },
      signal: options?.signal,
    });
  }

  issueCredential(
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<Record<string, string>> {
    return this.call('POST', '/v1/manage/credentials', {
      body: payload,
      signal: options?.signal,
    }) as Promise<Record<string, string>>;
  }

  revokeCredential(
    keyId: string,
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<void> {
    return this.call('POST', `/v1/manage/credentials/${encodeURIComponent(keyId)}/revoke`, {
      body: payload,
      signal: options?.signal,
    }).then(() => undefined);
  }

  writeOff(
    reservationId: string,
    payload: Readonly<Record<string, unknown>>,
    options?: RequestOptions,
  ): Promise<number> {
    return this.numberCall(
      'POST',
      `/v1/manage/reservations/${encodeURIComponent(reservationId)}/writeoff`,
      payload,
      options?.signal,
    );
  }
}
