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

export interface OpenAIClientLike {
  readonly chat: { readonly completions: { readonly create: Callable } };
  readonly responses: { readonly create: Callable };
  readonly embeddings: { readonly create: Callable };
}

/** The parts of an OpenAI client that batches use. */
export interface OpenAIBatchClientLike {
  readonly files: { readonly create: Callable; readonly content: Callable };
  readonly batches: {
    readonly create: Callable;
    readonly retrieve: Callable;
    readonly cancel: Callable;
    readonly list: Callable;
  };
}

export interface OpenAICalls {
  chat<C extends OpenAIClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<NonStreamResult<CallResult<C['chat']['completions']['create']>>>;
  chatStream<C extends OpenAIClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<GuardedStream<StreamItem<CallResult<C['chat']['completions']['create']>>>>;
  responses<C extends OpenAIClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<NonStreamResult<CallResult<C['responses']['create']>>>;
  responsesStream<C extends OpenAIClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<GuardedStream<StreamItem<CallResult<C['responses']['create']>>>>;
  embeddings<C extends OpenAIClientLike>(
    client: C,
    params: Record<string, unknown>,
    options?: GuardedCallOptions,
  ): Promise<NonStreamResult<CallResult<C['embeddings']['create']>>>;
  /**
   * Submit many requests as one provider batch. `items` are pairs of a unique custom id and the
   * parameters of the single call. All of them are reserved before anything is submitted.
   */
  submitBatch(
    client: OpenAIBatchClientLike,
    items: readonly BatchRequest[],
    options?: SubmitBatchOptions,
  ): Promise<Batch>;
  /** An open batch by its UsageGate id, also in another process that uses the same `spoolDir`. */
  batch(client: OpenAIBatchClientLike, id: string): Promise<Batch>;
  /** Every batch of this provider that is not settled yet, oldest first. */
  batches(client: OpenAIBatchClientLike): Promise<Batch[]>;
}

/** Create guarded calls for OpenAI's official JavaScript SDK (and OpenAI-compatible clients). */
export function openai(ug: UsageGateClient): OpenAICalls {
  return {
    chat(client, params, options) {
      return guardedCall(ug, 'openai', 'chat.completions', client, params, options);
    },
    chatStream(client, params, options) {
      return guardedStream(ug, 'openai', 'chat.completions', client, params, options);
    },
    responses(client, params, options) {
      return guardedCall(ug, 'openai', 'responses', client, params, options);
    },
    responsesStream(client, params, options) {
      return guardedStream(ug, 'openai', 'responses', client, params, options);
    },
    embeddings(client, params, options) {
      return guardedCall(ug, 'openai', 'embeddings', client, params, options);
    },
    submitBatch(client, items, options) {
      return submitBatch(ug, 'openai', client, items, options);
    },
    batch(client, id) {
      return openBatch(ug, 'openai', client, id);
    },
    batches(client) {
      return openBatches(ug, 'openai', client);
    },
  } as OpenAICalls;
}

export type UsageGateWithOpenAI = UsageGateClient & { readonly openai: OpenAICalls };

/** Attach an `openai` namespace to a client without global monkey-patching. */
export function withOpenAI<T extends UsageGateClient>(ug: T): T & { readonly openai: OpenAICalls } {
  const calls = openai(ug);
  Object.defineProperty(ug, 'openai', { value: calls, enumerable: true, configurable: true });
  return ug as T & { readonly openai: OpenAICalls };
}
