import { useQuery } from "@tanstack/react-query";
import { useApi } from "@/api/context";
import { useOrg } from "@/api/queries";
import type { Job } from "@/api/types";
import { Spinner } from "@/design/primitives";
import { Badge } from "@/design/status";
import { ErrorState } from "@/design/states";

/** Statuses after which the server's worker will not touch the job again. */
const FINAL = new Set(["done", "failed", "cancelled", "dead"]);
/** Poll interval while a background job is pending; the server worker loop runs every few seconds. */
const POLL_MS = 2000;

export function isFinal(job: Job | undefined): boolean {
  return !!job && FINAL.has(job.status);
}

/** Polls GET /v1/jobs/{id} until the job reaches a final status. */
export function useJob(id: string | null) {
  const api = useApi();
  const org = useOrg();
  return useQuery({
    queryKey: [org, "job", id],
    queryFn: ({ signal }) => api.job(id!, signal),
    enabled: !!id,
    refetchInterval: (q) => (isFinal(q.state.data) ? false : POLL_MS),
  });
}

export function JobStatus({ id, label }: { id: string; label: string }) {
  const job = useJob(id);
  if (job.isError) return <ErrorState compact error={job.error} />;
  const j = job.data;
  const final = isFinal(j);
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-md border border-line bg-bg-2 px-3 py-2 text-xs" role="status" aria-live="polite">
      {!final ? <Spinner className="size-3.5" /> : null}
      <span className="text-fg-2">{label}</span>
      <Badge tone={j?.status === "done" ? "ok" : j?.status === "failed" || j?.status === "dead" ? "danger" : "neutral"}>{j?.status ?? "submitted"}</Badge>
      {j?.result && final ? <code className="truncate font-mono text-[11px] text-fg-3">{JSON.stringify(j.result)}</code> : null}
    </div>
  );
}
