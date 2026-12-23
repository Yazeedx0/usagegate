import type { UsageGateClient } from './client.js';
import {
  guardedCall,
  guardedStream,
  type GuardedCallOptions,
  type GuardedStream,
} from './provider-bindings.js';
import { openBatch, openBatches, submitBatch, type Batch, type SubmitBatchOptions } from './batches.js';
import type { BatchRequest } from './batch-drivers.js';

type Callable = (...args: never[]) => unknown;
type CallResult<F> = F extends Callable ? Awaited<ReturnType<F>> : unknown;
type NonStreamResult<R> = R extends AsyncIterable<unknown> ? never : R;
type StreamItem<R> = R extends AsyncIterable<infer T> ? T : never;

export interface GoogleGenAIClientLike {
  readonly models: {
    readonly generateContent: Callable;
    readonly generateContentStream: Callable;
  };
}

/** The parts of a Google GenAI client that batches use. */
export interface GoogleBatchClientLike {
  readonly batches: {
    readonly create: Callable;
    readonly get: Callable;
    readonly cancel: Callable;
    readonly list: Callable;
  };
}

export interface GoogleCalls {
  generateContent<C extends GoogleGenAIClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<NonStreamResult<CallResult<C['models']['generateContent']>>>;
  generateContentStream<C extends GoogleGenAIClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<GuardedStream<StreamItem<CallResult<C['models']['generateContentStream']>>>>;
  /**
   * Submit many requests as one provider batch. `items` are pairs of a unique custom id and the
   * parameters of the single call. All of them are reserved before anything is submitted.
   */
  submitBatch(
    client: GoogleBatchClientLike,
    items: readonly BatchRequest[],
    options?: SubmitBatchOptions,
  ): Promise<Batch>;
  /** An open batch by its UsageGate id, also in another process that uses the same `spoolDir`. */
  batch(client: GoogleBatchClientLike, id: string): Promise<Batch>;
  /** Every batch of this provider that is not settled yet, oldest first. */
  batches(client: GoogleBatchClientLike): Promise<Batch[]>;
}

/** Create guarded calls for the official Google GenAI JavaScript SDK. */
export function google(ug: UsageGateClient): GoogleCalls {
  return {
    generateContent(client, params, options) {
      return guardedCall(ug, 'google', 'generate_content', client, params, options);
    },
    generateContentStream(client, params, options) {
      return guardedStream(ug, 'google', 'generate_content', client, params, options);
    },
    submitBatch(client, items, options) {
      return submitBatch(ug, 'google', client, items, options);
    },
    batch(client, id) {
      return openBatch(ug, 'google', client, id);
    },
    batches(client) {
      return openBatches(ug, 'google', client);
    },
  } as GoogleCalls;
}

export function withGoogle<T extends UsageGateClient>(
  ug: T,
): T & { readonly google: GoogleCalls } {
  const calls = google(ug);
  Object.defineProperty(ug, 'google', { value: calls, enumerable: true, configurable: true });
  return ug as T & { readonly google: GoogleCalls };
}
