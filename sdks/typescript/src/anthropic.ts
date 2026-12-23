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

export interface AnthropicClientLike {
  readonly messages: { readonly create: Callable };
}

/** The parts of an Anthropic client that batches use. */
export interface AnthropicBatchClientLike {
  readonly messages: {
    readonly batches: {
      readonly create: Callable;
      readonly retrieve: Callable;
      readonly cancel: Callable;
      readonly results: Callable;
    };
  };
}

export interface AnthropicCalls {
  messages<C extends AnthropicClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<NonStreamResult<CallResult<C['messages']['create']>>>;
  messagesStream<C extends AnthropicClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<GuardedStream<StreamItem<CallResult<C['messages']['create']>>>>;
  /**
   * Submit many requests as one provider batch. `items` are pairs of a unique custom id and the
   * parameters of the single call. All of them are reserved before anything is submitted.
   */
  submitBatch(
    client: AnthropicBatchClientLike,
    items: readonly BatchRequest[],
    options?: SubmitBatchOptions,
  ): Promise<Batch>;
  /** An open batch by its UsageGate id, also in another process that uses the same `spoolDir`. */
  batch(client: AnthropicBatchClientLike, id: string): Promise<Batch>;
  /** Every batch of this provider that is not settled yet, oldest first. */
  batches(client: AnthropicBatchClientLike): Promise<Batch[]>;
}

/** Create guarded calls for Anthropic's official TypeScript SDK. */
export function anthropic(ug: UsageGateClient): AnthropicCalls {
  return {
    messages(client, params, options) {
      return guardedCall(ug, 'anthropic', 'messages', client, params, options);
    },
    messagesStream(client, params, options) {
      return guardedStream(ug, 'anthropic', 'messages', client, params, options);
    },
    submitBatch(client, items, options) {
      return submitBatch(ug, 'anthropic', client, items, options);
    },
    batch(client, id) {
      return openBatch(ug, 'anthropic', client, id);
    },
    batches(client) {
      return openBatches(ug, 'anthropic', client);
    },
  } as AnthropicCalls;
}

export function withAnthropic<T extends UsageGateClient>(
  ug: T,
): T & { readonly anthropic: AnthropicCalls } {
  const calls = anthropic(ug);
  Object.defineProperty(ug, 'anthropic', { value: calls, enumerable: true, configurable: true });
  return ug as T & { readonly anthropic: AnthropicCalls };
}
