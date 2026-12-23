export interface ClosableClient {
  close(timeoutMs?: number): Promise<void>;
}

export interface GracefulShutdownOptions {
  readonly signals?: readonly NodeJS.Signals[];
  readonly timeoutMs?: number;
  readonly onError?: (error: Error) => void;
}

/**
 * Explicit graceful shutdown helper. Installs signal handlers that close the client (flush
 * with a bound, then stop the shipper) and re-raise the signal's default exit behaviour.
 * Call the returned disposer to remove the handlers.
 */
export function installGracefulShutdown(
  client: ClosableClient,
  options: GracefulShutdownOptions = {},
): () => void {
  const signals = options.signals ?? (['SIGTERM', 'SIGINT'] as const);
  const timeoutMs = options.timeoutMs ?? 10_000;
  let closing = false;
  const handler = (signal: NodeJS.Signals): void => {
    if (closing) return;
    closing = true;
    void client
      .close(timeoutMs)
      .catch((error: unknown) => {
        options.onError?.(error instanceof Error ? error : new Error(String(error)));
      })
      .finally(() => {
        for (const installed of signals) {
          process.off(installed, handlers.get(installed)!);
        }
        if (process.listenerCount(signal) === 0) {
          process.kill(process.pid, signal);
        }
      });
  };
  const handlers = new Map<NodeJS.Signals, () => void>();
  for (const signal of signals) {
    const listener = (): void => handler(signal);
    handlers.set(signal, listener);
    process.on(signal, listener);
  }
  return () => {
    for (const [signal, listener] of handlers) {
      process.off(signal, listener);
    }
  };
}
