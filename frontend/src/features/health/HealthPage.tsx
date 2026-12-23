import { useQuery } from "@tanstack/react-query";
import { CircleSlash } from "lucide-react";
import type { ReactNode } from "react";
import { useApi } from "@/api/context";
import { useOrg, useRecords } from "@/api/queries";
import type { HealthRow, JobRow } from "@/api/types";
import { useConnection } from "@/app/realtime";
import { Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Tip } from "@/design/overlay";
import { Skeleton } from "@/design/primitives";
import { Badge, HealthBadge, type Health } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { nano } from "@/lib/money";
import { fmtFull, relative } from "@/lib/time";

const ASSUMPTIONS: Record<string, string> = {
  S2: "Local spool fsync reaches stable storage",
  S3: "Database commit is durable before acknowledgement",
  S5: "Replication / failover preserves committed admissions",
};

export function HealthPage() {
  const api = useApi();
  const org = useOrg();
  const health = useRecords("health", { limit: 1 }, { refetchInterval: 10_000 });
  const jobs = useRecords("jobs", { limit: 50 }, { refetchInterval: 15_000 });
  const findings = useRecords("findings", { limit: 50 }, { refetchInterval: 30_000 });
  const leases = useRecords("leases", { limit: 100 }, { refetchInterval: 30_000 });
  const repairs = useRecords("repairs", { limit: 20 });
  const ready = useQuery({ queryKey: [org, "ready"], queryFn: () => api.ready(), refetchInterval: 10_000 });
  const conn = useConnection((s) => s.status);
  const h = health.data?.items[0] as HealthRow | undefined;
  const jobRows = (jobs.data?.items ?? []) as JobRow[];
  const failed = jobRows.filter((j) => j.status === "failed");
  const findingRows = (findings.data?.items ?? []) as Record<string, unknown>[];

  const overall: Health = !h ? "unknown" : h.audit_findings > 0 || failed.length > 0 || ready.data === false ? "danger" : h.backlog > 1000 || (h.oldest_pending_seconds ?? 0) > 300 ? "warn" : "ok";

  return (
    <Page wide>
      <PageHeader
        title="System health"
        description="Operational state reported by the server. A metric the server does not report is shown as not reported, never as a healthy zero."
        actions={<span className="flex items-center gap-2 text-xs text-fg-3"><HealthBadge health={overall} />{health.dataUpdatedAt ? <>checked {relative(health.dataUpdatedAt)}</> : null}</span>}
      />
      {health.isError ? <ErrorState error={health.error} retry={() => void health.refetch()} /> : null}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <Tile label="API readiness" value={ready.isPending ? null : ready.data ? "Ready" : "Not ready"} tone={ready.data === false ? "danger" : ready.data ? "ok" : undefined} sub="/readyz" />
        <Tile label="Realtime stream" value={conn === "open" ? "Connected" : conn} tone={conn === "open" ? "ok" : "warn"} sub="/v1/events invalidation" />
        <Tile label="Durability mode" value={h?.mode ?? null} sub={h ? (h.strict_ok ? "Strict budgets can be enforced" : "Strict budgets unavailable in this mode") : undefined} tone={h && !h.strict_ok ? "warn" : undefined} />
        <SpoolTile at={h ? h.last_spool_contact : undefined} />
        <Tile label="Event backlog" value={h ? h.backlog.toLocaleString("en-US") : null} tone={h && h.backlog > 1000 ? "warn" : undefined} sub="Unposted inbox events" />
        <Tile label="Oldest pending event" value={h ? (h.oldest_pending_seconds === null ? "none pending" : `${h.oldest_pending_seconds.toLocaleString("en-US")} s`) : null} tone={h && (h.oldest_pending_seconds ?? 0) > 300 ? "warn" : undefined} sub="Settlement lag" />
        <Tile label="Facts posted (last minute)" value={h ? h.facts_posted_last_minute.toLocaleString("en-US") : null} sub="Ledger throughput" />
        <Tile label="Active reservations" value={h ? h.active_reservations.toLocaleString("en-US") : null} sub="Holds currently open" />
        <Tile label="Escrow allocated" value={h ? <Money nano={nano(h.escrow_nano)} /> : null} sub={`${leases.data?.items.length ?? 0}${leases.data?.more ? "+" : ""} leases`} />
        <Tile label="Counter audit findings" value={h ? String(h.audit_findings) : null} tone={h && h.audit_findings > 0 ? "danger" : h ? "ok" : undefined} sub="Counter vs ledger drift" />
        <Tile label="Failed jobs" value={jobs.isPending ? null : String(failed.length)} tone={failed.length ? "danger" : "ok"} sub={`${jobRows.length} recent jobs`} />
        <Tile label="Repairs recorded" value={repairs.isPending ? null : `${repairs.data?.items.length ?? 0}${repairs.data?.more ? "+" : ""}`} sub="Recovery actions" />
        <Tile label="Admission DB latency" value={h?.admission_database_p50_us != null ? `${ms(h.admission_database_p50_us)} / ${ms(h.admission_database_p95_us)} / ${ms(h.admission_database_p99_us)} ms` : null} sub="p50 / p95 / p99 · database timing only" />
        <Tile label="Admissions / min" value={h?.admissions_last_minute != null ? h.admissions_last_minute.toLocaleString("en-US") : null} sub="Attributed admissions" />
        <Tile label="Settlements / min" value={h?.settlements_last_minute != null ? h.settlements_last_minute.toLocaleString("en-US") : null} sub="Reservations reaching a terminal state" />
        <Tile label="Ingestion lag p95" value={h?.ingestion_lag_p95_ms != null ? `${h.ingestion_lag_p95_ms} ms` : null} sub="Received to posted (last 15 min)" />
        <Tile label="Escrow utilization" value={h?.escrow_utilization_percent != null ? `${h.escrow_utilization_percent}%` : null} sub="Open escrow against active limits" />
        <Tile label="Topology changes" value={h?.topology_changes != null ? String(h.topology_changes) : null} sub={h?.last_topology_change_at ? `last ${relative(h.last_topology_change_at)}` : "No recorded failover"} />
      </div>

      <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-2">
        <Panel title="Durability assumptions" description="Each guarantee holds only under the assumptions the server verified or was told to trust">
          {!h ? <Skeleton className="m-4 h-16" /> : (
            <ul className="divide-y divide-line/60">
              {h.assumptions.map((a) => {
                const [id = a, how = ""] = a.split(":");
                return (
                  <li key={a} className="flex items-center justify-between gap-3 px-4 py-2 text-xs">
                    <span><span className="font-mono text-fg-1">{id}</span> <span className="text-fg-3">{ASSUMPTIONS[id] ?? ""}</span></span>
                    <Badge tone={how === "verified" ? "ok" : how === "attested" ? "info" : "warn"}>{how || "declared"}</Badge>
                  </li>
                );
              })}
              {h.assumptions.length === 0 ? <li className="px-4 py-2 text-xs text-fg-3">No assumptions declared.</li> : null}
            </ul>
          )}
        </Panel>
        <Panel title="Not reported by this server" description="Shown so a missing signal is never read as healthy">
          <ul className="grid grid-cols-1">
            {["End-to-end network admission latency", "Client spool depth (local to each SDK)", "Database connection pool utilization", "Lock wait time", "Streaming replication lag and HA manager state"].map((m) => (
              <li key={m} className="flex items-center gap-2 border-b border-line/60 px-4 py-2 text-xs text-fg-3 last:border-0"><CircleSlash className="size-3.5 text-fg-4" />{m}</li>
            ))}
          </ul>
          <p className="border-t border-line px-4 py-2 text-[11px] text-fg-4">Database timing percentiles above exclude network and SDK time. Spool depth and HA-manager state are outside the server's observation boundary; they are never guessed as zero.</p>
        </Panel>
      </div>

      <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-2">
        <Panel title="Worker heartbeats" description="Background workers report per-tenant liveness while running">
          {!h ? <Skeleton className="m-4 h-20" /> : (h.worker_heartbeats ?? []).length === 0 ? <EmptyState compact title="No worker heartbeats yet">Start the settlement and operations workers to report heartbeats.</EmptyState> : (
            <ul className="divide-y divide-line/60">
              {(h.worker_heartbeats ?? []).map((w) => (
                <li key={`${w.worker}-${w.kind}`} className="flex items-center justify-between gap-3 px-4 py-2 text-xs">
                  <span className="flex items-center gap-2"><span className={`size-1.5 rounded-full ${w.age_seconds <= 90 ? "bg-ok" : "bg-warn"}`} role="img" aria-label={w.age_seconds <= 90 ? "healthy" : "stale"} /><span className="font-mono text-fg-1">{w.worker}</span><span className="text-fg-3">{w.kind}</span></span>
                  <span className="text-fg-3" title={fmtFull(w.at)}>{w.age_seconds <= 90 ? "healthy" : "stale"} · {w.age_seconds}s ago</span>
                </li>
              ))}
            </ul>
          )}
        </Panel>
        <Panel title="Background jobs" bodyClassName="overflow-x-auto">
          {jobs.isPending ? <Skeleton className="m-4 h-20" /> : jobRows.length === 0 ? <EmptyState compact title="No jobs recorded" /> : (
            <table className="w-full text-xs">
              <thead><tr className="border-b border-line text-fg-3"><th className="px-4 py-1.5 text-start font-[550]">Kind</th><th className="px-3 py-1.5 text-start font-[550]">Status</th><th className="px-3 py-1.5 text-end font-[550]">Attempts</th><th className="px-4 py-1.5 text-end font-[550]">Updated</th></tr></thead>
              <tbody>
                {jobRows.map((j) => (
                  <tr key={j.id} className="border-b border-line/60">
                    <td className="px-4 py-1.5 font-mono">{j.kind}{j.status === "failed" && j.result ? <div className="truncate font-sans text-[11px] text-danger">{String((j.result as Record<string, unknown>).error ?? JSON.stringify(j.result)).slice(0, 120)}</div> : null}</td>
                    <td className="px-3 py-1.5"><Badge tone={j.status === "failed" ? "danger" : j.status === "done" ? "ok" : j.status === "running" ? "accent" : "neutral"}>{j.status}</Badge></td>
                    <td className="num px-3 py-1.5 text-end">{j.attempts}</td>
                    <td className="px-4 py-1.5 text-end text-fg-3" title={fmtFull(j.updated)}>{relative(j.updated)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
        <Panel title="Counter audit findings" description="Differences between budget counters and the ledger">
          {findings.isPending ? <Skeleton className="m-4 h-20" /> : findingRows.length === 0 ? <EmptyState compact title="No findings">Counters agree with the ledger.</EmptyState> : (
            <ul className="divide-y divide-line/60">
              {findingRows.map((f, i) => <li key={i} className="px-4 py-2 font-mono text-[11px] text-danger">{JSON.stringify(f)}</li>)}
            </ul>
          )}
        </Panel>
      </div>
    </Page>
  );
}

/** Microseconds as milliseconds. A missing percentile stays unknown. */
function ms(us: number | null | undefined): string {
  return us == null ? "—" : (us / 1000).toLocaleString("en-US", { maximumFractionDigits: 1 });
}

/** A contact time ahead of this browser's clock is clock skew, never a reading to trust as "recent". */
function SpoolTile({ at }: { at: string | null | undefined }) {
  if (at === undefined) return <Tile label="Last spool contact" value={null} />;
  if (at === null) return <Tile label="Last spool contact" value="never" sub="No SDK spool has reported" />;
  const ahead = Date.parse(at) - Date.now();
  if (ahead > 60_000) {
    return <Tile label="Last spool contact" value="Clock skew" tone="warn" sub={`Server reports ${fmtFull(at)}, ${Math.round(ahead / 60_000)} min ahead of this browser`} />;
  }
  return <Tile label="Last spool contact" value={relative(at)} sub={fmtFull(at)} />;
}

function Tile({ label, value, sub, tone }: { label: string; value: ReactNode | null; sub?: string; tone?: "ok" | "warn" | "danger" }) {
  return (
    <div className="rounded-lg border border-line bg-bg-1 px-4 py-3">
      <div className="flex items-center justify-between text-xs text-fg-3">
        {label}
        {tone ? <span className={cn("size-1.5 rounded-full", tone === "ok" ? "bg-ok" : tone === "warn" ? "bg-warn" : "bg-danger")} role="img" aria-label={tone} /> : null}
      </div>
      {value === null ? (
        <Tip content="Waiting for the server, or not reported."><Skeleton className="mt-1.5 h-6 w-20" /></Tip>
      ) : (
        <div className={cn("num mt-0.5 text-lg font-[560] first-letter:uppercase", tone === "danger" && "text-danger", tone === "warn" && "text-warn")}>{value}</div>
      )}
      {sub ? <div className="truncate text-[11px] text-fg-4">{sub}</div> : null}
    </div>
  );
}
