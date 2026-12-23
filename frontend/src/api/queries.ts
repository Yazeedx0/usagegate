import { QueryClient, keepPreviousData, useMutation, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { useMemo } from "react";
import { useApi } from "./context";
import { ApiError, isApiError } from "./errors";
import type * as T from "./types";
import type { TimeRange } from "@/lib/time";

export function createQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 20_000,
        gcTime: 5 * 60_000,
        refetchOnWindowFocus: true,
        // Only idempotent reads that failed transiently are retried, at most twice.
        retry: (count, error) => count < 2 && isApiError(error) && error.retryable,
        retryDelay: (attempt) => Math.min(4000, 600 * 2 ** attempt),
      },
      // Financial mutations are never retried automatically: the user decides.
      mutations: { retry: false },
    },
  });
}

export type Filters = Partial<Pick<T.PeriodInput, "node" | "provider" | "model" | "tag" | "value">>;

export function period(range: Pick<TimeRange, "start" | "end">, extra: Partial<T.PeriodInput> = {}): T.PeriodInput {
  return { start: range.start, end: range.end, timezone: "UTC", group: "day", limit: 100, offset: 0, ...extra };
}

/** Query keys are scoped by organization so tenant data never shares cache entries. */
export const keys = {
  all: (org: string) => [org] as const,
  overview: (org: string, p: T.PeriodInput) => [org, "overview", p] as const,
  spending: (org: string, p: T.PeriodInput) => [org, "spending", p] as const,
  records: (org: string, r: T.RecordResource, q: T.PageQuery) => [org, "records", r, q] as const,
  request: (org: string, id: string) => [org, "request", id] as const,
  capabilities: (org: string) => [org, "capabilities"] as const,
  users: (org: string) => [org, "users"] as const,
  sessions: (org: string) => [org, "sessions"] as const,
  proposal: (org: string, id: string) => [org, "proposal", id] as const,
  conversation: (org: string, id: string) => [org, "conversation", id] as const,
  views: (org: string, page: T.SavedViewPage) => [org, "views", page] as const,
  search: (org: string, query: string) => [org, "resource-search", query] as const,
};

/** Map realtime invalidation resources (server `revision()` keys) to cached queries. */
export const REALTIME_MAP: Record<string, (T.RecordResource | "overview" | "spending" | "request")[]> = {
  budgets: ["budgets", "counters", "settings", "audit", "overview"],
  alerts: ["alerts", "deliveries"],
  spending: ["overview", "spending", "requests", "ledger", "entries", "counters", "uncertain", "holds", "request", "attempts", "timeline"],
  reconciliation: ["audit", "ledger", "settings"],
  jobs: ["jobs", "health"],
  backlog: ["health", "usage"],
  durability: ["health"],
};

export function invalidateResources(client: QueryClient, org: string, resources: string[]) {
  const targets = new Set(resources.flatMap((r) => REALTIME_MAP[r] ?? []));
  void client.invalidateQueries({
    predicate: (q) => {
      const k = q.queryKey as QueryKey;
      if (k[0] !== org) return false;
      if (k[1] === "records") return targets.has(k[2] as T.RecordResource);
      return targets.has(k[1] as "overview");
    },
  });
}

export function useOrg(): string {
  const client = useQueryClient();
  return (client.getQueryData(["session"]) as T.Identity | undefined)?.organization ?? "anonymous";
}

export function useOverview(p: T.PeriodInput, enabled = true) {
  const api = useApi();
  const org = useOrg();
  return useQuery({
    queryKey: keys.overview(org, p),
    queryFn: ({ signal }) => api.overview(p, signal),
    placeholderData: keepPreviousData,
    enabled,
  });
}

export function useSpending(p: T.PeriodInput, enabled = true) {
  const api = useApi();
  const org = useOrg();
  return useQuery({
    queryKey: keys.spending(org, p),
    queryFn: ({ signal }) => api.spending(p, signal),
    placeholderData: keepPreviousData,
    enabled,
  });
}

export function useRequestSearch(query: T.RequestQuery, options: { enabled?: boolean } = {}) {
  const api = useApi();
  const org = useOrg();
  return useQuery({
    queryKey: [org, "request-search", query],
    queryFn: ({ signal }) => api.requests(query, signal),
    placeholderData: keepPreviousData,
    enabled: options.enabled ?? true,
  });
}

export function useRecords<R extends T.RecordResource>(resource: R, query: T.PageQuery = {}, options: { enabled?: boolean; refetchInterval?: number } = {}) {
  const api = useApi();
  const org = useOrg();
  const q = useMemo(() => ({ q: query.q ?? "", limit: query.limit ?? 100, offset: query.offset ?? 0 }), [query.q, query.limit, query.offset]);
  return useQuery({
    queryKey: keys.records(org, resource, q),
    queryFn: ({ signal }) => api.records(resource, q, signal),
    placeholderData: keepPreviousData,
    enabled: options.enabled ?? true,
    refetchInterval: options.refetchInterval,
  });
}

export function useViews(page: T.SavedViewPage) {
  const api = useApi();
  const org = useOrg();
  return useQuery({
    queryKey: keys.views(org, page),
    queryFn: ({ signal }) => api.views(page, signal),
  });
}

export function useResourceSearch(query: string, enabled: boolean) {
  const api = useApi();
  const org = useOrg();
  return useQuery({
    queryKey: keys.search(org, query),
    queryFn: ({ signal }) => api.searchResources(query, signal),
    enabled: enabled && query.trim().length >= 2,
    staleTime: 15_000,
    placeholderData: keepPreviousData,
  });
}

export function useRequestDetail(id: string | null) {
  const api = useApi();
  const org = useOrg();
  return useQuery({
    queryKey: keys.request(org, id ?? ""),
    queryFn: ({ signal }) => api.requestDetail(id!, signal),
    enabled: Boolean(id),
  });
}

export function useCapabilities() {
  const api = useApi();
  const org = useOrg();
  return useQuery({ queryKey: keys.capabilities(org), queryFn: () => api.capabilities(), staleTime: 5 * 60_000 });
}

/** Mutation helper: invalidates the listed record resources after the server confirms success. */
export function useFinancialMutation<V, R>(fn: (vars: V) => Promise<R>, invalidate: (T.RecordResource | "overview" | "spending")[]) {
  const client = useQueryClient();
  const org = useOrg();
  return useMutation<R, ApiError, V>({
    mutationFn: fn,
    onSuccess: () => {
      void client.invalidateQueries({
        predicate: (q) => {
          const k = q.queryKey;
          if (k[0] !== org) return false;
          return k[1] === "records" ? invalidate.includes(k[2] as T.RecordResource) : invalidate.includes(k[1] as "overview");
        },
      });
    },
  });
}
