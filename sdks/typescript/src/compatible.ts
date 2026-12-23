import type { UsageGateClient } from './client.js';
import type { Bound } from './contracts.js';
import {
  guardedCall,
  guardedStream,
  type GuardedCallOptions,
  type GuardedStream,
} from './provider-bindings.js';
import { openBatch, openBatches, submitBatch, type Batch, type SubmitBatchOptions } from './batches.js';
import type { BatchRequest } from './batch-drivers.js';

export interface CompatibleCalls {
  chat<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<T>;
  chatStream<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<GuardedStream<T>>;
  responses<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<T>;
  responsesStream<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<GuardedStream<T>>;
  embeddings<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<T>;
  messages<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<T>;
  messagesStream<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<GuardedStream<T>>;
  generateContent<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<T>;
  generateContentStream<T = unknown>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions): Promise<GuardedStream<T>>;
  /** Refused unless the provider has a verified batch driver (OpenAI, Anthropic, Gemini). */
  submitBatch(client: unknown, items: readonly BatchRequest[], options?: SubmitBatchOptions): Promise<Batch>;
  batch(client: unknown, id: string): Promise<Batch>;
  batches(client: unknown): Promise<Batch[]>;
}

/**
 * Guarded calls for a registered provider endpoint. Compatible providers reuse the native
 * protocol's adapters and shapers, are always provisional, and never strict-eligible.
 */
export function providerCalls(ug: UsageGateClient, provider: string): CompatibleCalls {
  // Validate the provider is known for at least one endpoint.
  if (ug.capabilities(provider).length === 0) {
    throw new Error(
      `${JSON.stringify(provider)} is not a registered provider; see the provider matrix or ` +
        'call registerProvider()',
    );
  }
  const bind = <T,>(api: string, client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
    guardedCall<T>(ug, provider, api, client, params, options);
  const stream = <T,>(api: string, client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
    guardedStream<T>(ug, provider, api, client, params, options);
  return {
    chat: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      bind<T>('chat.completions', client, params, options),
    chatStream: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      stream<T>('chat.completions', client, params, options),
    responses: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      bind<T>('responses', client, params, options),
    responsesStream: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      stream<T>('responses', client, params, options),
    embeddings: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      bind<T>('embeddings', client, params, options),
    messages: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      bind<T>('messages', client, params, options),
    messagesStream: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      stream<T>('messages', client, params, options),
    generateContent: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      bind<T>('generate_content', client, params, options),
    generateContentStream: <T,>(client: unknown, params: Record<string, unknown>, options?: GuardedCallOptions) =>
      stream<T>('generate_content', client, params, options),
    submitBatch: (client, items, options) => submitBatch(ug, provider, client, items, options),
    batch: (client, id) => openBatch(ug, provider, client, id),
    batches: (client) => openBatches(ug, provider, client),
  };
}

export function withProvider<T extends UsageGateClient>(
  ug: T,
): T & { provider(name: string): CompatibleCalls } {
  Object.defineProperty(ug, 'provider', {
    value: (name: string) => providerCalls(ug, name),
    enumerable: true,
    configurable: true,
  });
  return ug as T & { provider(name: string): CompatibleCalls };
}

export type { Bound };
