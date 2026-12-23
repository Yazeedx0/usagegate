export interface WorkerRequest {
  readonly id: number;
  readonly cmd: string;
  readonly [key: string]: unknown;
}

export interface WorkerSuccess {
  readonly id: number;
  readonly ok: true;
  readonly result: unknown;
}

export interface WorkerFailure {
  readonly id: number;
  readonly ok: false;
  readonly error: { readonly name: string; readonly message: string; readonly code?: string };
}

export type WorkerReply = WorkerSuccess | WorkerFailure;

export interface OpenedSpoolInfo {
  readonly directory: string;
  readonly limit: number;
}

export interface BatchInfo {
  readonly instanceId: string;
  readonly end: number;
  readonly body: Uint8Array;
}

export interface StartResult {
  readonly instanceId: string;
  readonly adopted: readonly string[];
}

export interface WorkerPortLike {
  postMessage(message: unknown): void;
  on(event: 'message', listener: (message: unknown) => void): unknown;
  on(event: 'error', listener: (error: Error) => void): unknown;
  on(event: 'exit', listener: (code: number) => void): unknown;
  terminate(): Promise<number> | void;
}

/** SQLite settings in effect on the worker's connection, read back from the database. */
export interface DurabilitySettings {
  readonly journalMode: string;
  readonly synchronous: number;
  readonly fullfsync: number;
  readonly checkpointFullfsync: number;
  readonly lockingMode: string;
}

export const LEASE_UNAVAILABLE = 'lease_unavailable';

/** The lease was returned or cannot cover the debit. Nothing was written. */
export class LeaseUnavailableError extends Error {
  override name = 'LeaseUnavailableError';
  readonly code = LEASE_UNAVAILABLE;
}

export class WorkerRequestError extends Error {
  readonly remoteName: string;
  readonly code: string | undefined;

  constructor(error: { name: string; message: string; code?: string }) {
    super(error.message);
    this.name = error.name === 'Error' ? 'SpoolWorkerError' : error.name;
    this.remoteName = error.name;
    this.code = error.code;
  }
}
