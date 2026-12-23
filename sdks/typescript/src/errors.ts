/**
 * Public error contract of the UsageGate SDK.
 *
 * Provider SDK exceptions are never wrapped: a guarded call re-throws the provider's own
 * exception from its final attempt unchanged. Errors raised by UsageGate itself have stable
 * `name` and `code` fields so applications and other SDKs can decode them identically.
 */

export interface UsageGateErrorOptions {
  readonly cause?: unknown;
}

export class UsageGateError extends Error {
  override name = 'UsageGateError';
  readonly code: string;

  constructor(message: string, code = 'usagegate_error', options?: UsageGateErrorOptions) {
    super(message, options?.cause === undefined ? undefined : { cause: options.cause });
    this.code = code;
  }
}

export class ConfigurationError extends UsageGateError {
  override name = 'ConfigurationError';

  constructor(message: string, options?: UsageGateErrorOptions) {
    super(message, 'configuration_error', options);
  }
}

export class UsageError extends UsageGateError {
  override name = 'UsageError';

  constructor(message: string, options?: UsageGateErrorOptions) {
    super(message, 'usage_error', options);
  }
}

export class BudgetExceeded extends UsageGateError {
  override name = 'BudgetExceeded';
  readonly reservationId: string;
  readonly node: string | null;
  readonly reason: string | null;
  readonly requestedNano: bigint;

  constructor(params: {
    readonly reservationId: string;
    readonly node: string | null;
    readonly reason: string | null;
    readonly requestedNano: bigint;
  }) {
    super(
      `budget exceeded at node ${params.node ?? 'unknown'} ` +
        `(${params.reason ?? 'insufficient headroom'}) for a hold of ` +
        `${params.requestedNano.toString()} nano-USD`,
      'budget_exceeded',
    );
    this.reservationId = params.reservationId;
    this.node = params.node;
    this.reason = params.reason;
    this.requestedNano = params.requestedNano;
  }
}

export class UnboundedRequest extends UsageGateError {
  override name = 'UnboundedRequest';
  readonly reasons: readonly string[];

  constructor(reasons: readonly string[]) {
    const copied = [...reasons];
    super(`request cannot be bounded: ${copied.join('; ')}`, 'unbounded_request');
    this.reasons = copied;
  }
}

/**
 * The admission API could not decide, and the failure policy does not let the call proceed.
 *
 * `policy` is `fail_closed` (the default, or an unknown policy) or `client_lease` when this
 * process holds no lease with enough capacity left. It is `fail_open` only if the client was
 * not created with `failOpen: true`. Nothing was dispatched.
 */
export class EnforcementUnavailable extends UsageGateError {
  override name = 'EnforcementUnavailable';
  readonly policy: string;
  readonly detail: string;

  constructor(policy: string, detail: string) {
    super(`enforcement unavailable (${policy}): ${detail}`, 'enforcement_unavailable');
    this.policy = policy;
    this.detail = detail;
  }
}

export class SpoolUnavailable extends UsageGateError {
  override name = 'SpoolUnavailable';

  constructor(message: string, options?: UsageGateErrorOptions, code = 'spool_unavailable') {
    super(message, code, options);
  }
}

/**
 * The call needs a durable dispatch intent, which an ephemeral spool cannot give (D20). Only
 * calls whose whole budget chain has the `fail_open` policy accept that. Nothing was dispatched.
 */
export class DurableSpoolRequired extends SpoolUnavailable {
  override name = 'DurableSpoolRequired';
  /** The failure policy of the call's budgets, or `strict` for a call made with `strict`. */
  readonly policy: string;

  constructor(policy: string) {
    super(
      `an ephemeral spool is only allowed for calls under a fail_open policy, not ${policy}; ` +
        "use durability: 'durable' with persistent storage",
      undefined,
      'durable_spool_required',
    );
    this.policy = policy;
  }
}

export class AdmissionRejected extends UsageGateError {
  override name = 'AdmissionRejected';
  readonly status: number;
  readonly errorCode: string;
  readonly serverMessage: string;

  constructor(status: number, code: string, message: string) {
    super(`admission rejected (${status} ${code}): ${message}`, code);
    this.status = status;
    this.errorCode = code;
    this.serverMessage = message;
  }
}

/** The server could not bound the request: nothing was reserved, and nothing was dispatched. */
export class UnboundedAdmission extends UnboundedRequest {
  override name = 'UnboundedAdmission';
  readonly status: number;
  readonly errorCode: string;
  readonly serverMessage: string;

  constructor(status: number, code: string, message: string, reasons: readonly string[]) {
    super(reasons.length > 0 ? reasons : [message]);
    this.status = status;
    this.errorCode = code;
    this.serverMessage = message;
  }
}

/**
 * The server cannot do what this SDK needs from it. Nothing was dispatched. The server stays
 * compatible with older SDKs, so it is upgraded first.
 */
export class IncompatibleServer extends UsageGateError {
  override name = 'IncompatibleServer';
  /** `measurement` (the server computes bounds) or `report` (it interprets reported usage). */
  readonly contract: 'measurement' | 'report';

  constructor(contract: 'measurement' | 'report') {
    super(
      `the UsageGate server does not support the ${contract} contract that this SDK uses. Upgrade ` +
        'the server (it stays compatible with older SDKs), or use the SDK release that belongs to it',
      'incompatible_server',
    );
    this.contract = contract;
  }
}

export class UsageNormalizationError extends Error {
  override name = 'UsageNormalizationError';
}

export class InconsistentUsageError extends UsageNormalizationError {
  override name = 'InconsistentUsageError';
}

export class InvalidUsageError extends UsageNormalizationError {
  override name = 'InvalidUsageError';
}

export class UsageNotFinalError extends UsageNormalizationError {
  override name = 'UsageNotFinalError';
}

export class FactError extends Error {
  override name = 'FactError';
}

export class UnknownOutcomeError extends UsageGateError {
  override name = 'UnknownOutcomeError';

  constructor(detail: string) {
    super(detail, 'unknown_outcome');
  }
}
