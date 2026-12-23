export { SDK_VERSION } from './version.js';

export {
  UsageGateClient,
  ScopedClient,
  type UsageGateClientOptions,
  type QuoteOptions,
  type ReserveOptions,
} from './client.js';
export {
  Batch,
  GROUP_SIZE as BATCH_GROUP_SIZE,
  type BatchItem,
  type BatchOutcomes,
  type SubmitBatchOptions,
  type WaitOptions,
} from './batches.js';
export type { BatchRequest, BatchStatus } from './batch-drivers.js';
export { Reservation, Attempt, type AttemptOptions, type Inspector } from './reservation.js';
export {
  CallState,
  usageOutcome,
  type AttemptRecord,
  type Enforcement,
  type Phase,
} from './lifecycle.js';
export type { EnforcementStatus, FailurePolicy } from './leases.js';
export { AdmissionClient, AdmissionUnknown, type AdmissionSettings } from './admission.js';
export {
  parseAdmissionResult,
  AdmissionRequest,
  Bound,
  Fact,
  UsageFact,
  UsageRecord,
  canonicalJson,
  DIMENSIONS,
  DEFAULT_LEASE_SECONDS,
  EXTEND_MARGIN_MS,
  MAX_BOUND_NANO as MAX_BOUND_NANO_CONTRACT,
  MAX_LEASE_SECONDS,
  MAX_TAGS,
  MAX_TAG_LENGTH,
  MAX_NAME_LENGTH,
  SCHEMA_VERSION,
  requireCount,
  requireDimension,
  validateInstanceId,
  type AdmissionResult,
  type AdmissionRequestInit,
  type AttemptOutcome,
  type BoundInit,
  type BoundQuality,
  type Conditions,
  type FactInit,
  type FactKind,
  type MeasuredCall,
  type OfflineCall,
  type Quantities,
  type ReleaseEvidence,
  type TopUpRequest,
  type UsageFactInit,
  type UsageRecordInit,
  type UsageStatus,
} from './contracts.js';
export {
  NANOS_PER_USD,
  INT64_MIN,
  INT64_MAX,
  MAX_BOUND_NANO,
  MAX_BUDGET_LIMIT,
  MoneyError,
  MoneyOverflowError,
  InvalidAmountError,
  nanoFromUsd,
  sumNano,
  formatUsd,
  toBigIntLossless,
  stringifyJsonLossless,
  assertInt64,
  type RoundedAmount,
} from './money.js';
export {
  parseJsonLossless,
  JsonDecodeError,
  isRecord,
  requireRecord,
  requireString,
  optionalString,
} from './json.js';
export {
  UsageGateError,
  ConfigurationError,
  UsageError,
  BudgetExceeded,
  UnboundedRequest,
  UnboundedAdmission,
  IncompatibleServer,
  EnforcementUnavailable,
  SpoolUnavailable,
  DurableSpoolRequired,
  AdmissionRejected,
  FactError,
  InconsistentUsageError,
  InvalidUsageError,
  UsageNotFinalError,
  UnknownOutcomeError,
} from './errors.js';
export {
  withCustomer,
  withCustomerAsync,
  currentCustomer,
  runWithGuardedContext,
  currentGuardContext,
  isUsageGateGuarded,
  runWithExternalMetering,
  isExternallyMetered,
  type GuardContext,
} from './context.js';
export {
  RequestShapeError,
  measureRequest,
  type Feature,
  type RequestMeasurement,
} from './measurement.js';
export { usageReporter, type StreamEnd, type UsageReport, type UsageReporter } from './report.js';
export {
  ANTHROPIC_RETRY,
  NO_RETRY,
  OPENAI_RETRY,
  AnthropicProfile,
  GenaiProfile,
  NoRetryProfile,
  OpenAIProfile,
  lowerHeaders,
  requireMaxRetries,
  type Failure,
  type RetryProfile,
} from './retry.js';
export {
  NonBillableRegistry,
  classify,
  inspectException,
  loadNonBillableRegistry,
  type AttemptFailure,
  type NonBillableEntry,
} from './outcomes.js';
export {
  builtinCapabilities,
  type Capability,
  type CapabilityLevel,
} from './capabilities.js';
export { SpoolRuntime, networkFilesystem } from './spool/spool.js';
export {
  installGracefulShutdown,
  type ClosableClient,
  type GracefulShutdownOptions,
} from './shutdown.js';
export { newUuidV7, isUuidV7, isUuid, uuidVersion } from './uuid.js';
export type { GuardedCallOptions, GuardedStream, Endpoint } from './provider-bindings.js';

import { UsageGateClient, type UsageGateClientOptions } from './client.js';

/** Alias for `new UsageGateClient(options)` for programs that prefer a factory function. */
export function createUsageGateClient(options: UsageGateClientOptions): UsageGateClient {
  return new UsageGateClient(options);
}
