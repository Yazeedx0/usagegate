export type ApiErrorKind =
  | "unauthenticated"
  | "forbidden"
  | "not_found"
  | "conflict"
  | "validation"
  | "unavailable"
  | "network"
  | "aborted"
  | "unsupported"
  | "server";

/** Normalized error. `message` is safe to show: it never contains request bodies or secrets. */
export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number;
  readonly code: string | undefined;
  readonly fields: { path: string; message: string }[];

  constructor(
    kind: ApiErrorKind,
    message: string,
    status = 0,
    code?: string,
    fields: { path: string; message: string }[] = [],
  ) {
    super(message);
    this.name = "ApiError";
    this.kind = kind;
    this.status = status;
    this.code = code;
    this.fields = fields;
  }

  /** Only idempotent reads that failed transiently are retried by the query layer. */
  get retryable(): boolean {
    return this.kind === "network" || this.kind === "unavailable" || this.kind === "server";
  }
}

/** A capability the server does not expose. Rendered as an explicit "not available" state. */
export class UnsupportedError extends ApiError {
  readonly gap: string;
  constructor(gap: string, message: string) {
    super("unsupported", message, 0, "unsupported");
    this.gap = gap;
  }
}

export function kindForStatus(status: number): ApiErrorKind {
  if (status === 401) return "unauthenticated";
  if (status === 403) return "forbidden";
  if (status === 404) return "not_found";
  if (status === 409) return "conflict";
  if (status === 422 || status === 400) return "validation";
  if (status === 503 || status === 502 || status === 504 || status === 429) return "unavailable";
  return "server";
}

export function isApiError(e: unknown): e is ApiError {
  return e instanceof ApiError;
}

export function describeError(e: unknown): string {
  if (isApiError(e)) return e.message;
  if (e instanceof Error) return e.message;
  return "Unexpected error";
}
