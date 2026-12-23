import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity, BellRing, Check, RotateCw, Sparkles, Webhook } from "lucide-react";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { useFinancialMutation, useOrg, useRecords } from "@/api/queries";
import type { AlertRow, AuditRow, Destination } from "@/api/types";
import { useSession } from "@/auth/session";
import { Pager } from "@/design/DataTable";
import { IdChip } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Button, Segmented, Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { fmtFull, relative } from "@/lib/time";
import { useUi } from "@/state/ui";
import { ReasonDialog } from "../shared/ReasonDialog";
import { useBudgetNodes } from "../shared/filters";
import { alertTitle } from "./describe";

const LIMIT = 50;

export type AlertLifecycle = "open" | "acknowledged" | "resolved";

/** Alert state lives in the server's versioned settings (resource alert_state, target alert id). */
export function useAlertStates() {
  const settings = useRecords("settings", { q: '"resource": "alert_state"', limit: 500 });
  const byId = useMemo(() => {
    const map = new Map<string, { state: AlertLifecycle; version: number; actor: string; at: string; reason: string }>();
    for (const r of (settings.data?.items ?? []) as AuditRow[]) {
      if (r.resource !== "alert_state") continue;
      const state = r.configuration.state === "resolved" ? "resolved" : "acknowledged";
      map.set(r.target, { state, version: r.version, actor: r.actor, at: r.changed_at, reason: r.reason });
    }
    return map;
  }, [settings.data]);
  return { byId, loading: settings.isPending };
}

const STATES = [
  { value: "", label: "Any state" },
  { value: "open", label: "Open" },
  { value: "acknowledged", label: "Acknowledged" },
  { value: "resolved", label: "Resolved" },
];
const KINDS = [
  { value: "", label: "All" },
  { value: "exhausted", label: "Exhausted" },
  { value: "threshold", label: "Threshold" },
  { value: "discrepancy", label: "Billing" },
  { value: "catalog_failure", label: "Pricing" },
];

export function AlertsPage() {
  const [params, setParams] = useSearchParams();
  const kind = params.get("kind") ?? "";
  const offset = Number(params.get("offset") ?? 0) || 0;
  const alerts = useRecords("alerts", { q: kind ? `"kind": "${kind}"` : "", limit: LIMIT, offset });
  const seenAt = useUi((s) => s.notificationsSeenAt);
  const markSeen = useUi((s) => s.markNotificationsSeen);
  const { byId: states } = useAlertStates();
  const stateFilter = params.get("state") ?? "";
  // State is a settings overlay, so the filter applies to the loaded page (the records API cannot join it).
  const items = ((alerts.data?.items ?? []) as AlertRow[]).filter((a) => !stateFilter || (states.get(a.alert_id)?.state ?? "open") === stateFilter);
  const selected = items.find((a) => a.alert_id === params.get("id")) ?? items[0];
  const unread = items.filter((a) => !seenAt || a.created_at > seenAt).length;

  return (
    <Page wide>
      <PageHeader
        title="Alerts"
        description="Raised by the server from budget counters, billing reconciliation and price catalog sync. Delivered by the configured channels."
        actions={unread ? <Button size="sm" variant="outline" icon={<Check className="size-3.5" />} onClick={markSeen}>Mark {unread} as read</Button> : null}
      />
      <div className="grid grid-cols-1 gap-4 items-start xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
        <Panel bodyClassName="flex flex-col">
          <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2.5">
            <Segmented label="Alert kind" value={kind} onChange={(k) => setParams((p) => { const n = new URLSearchParams(p); if (k) n.set("kind", k); else n.delete("kind"); n.delete("offset"); return n; }, { replace: true })} options={KINDS} />
            <select aria-label="Alert state" className="ms-auto h-7 rounded-md border border-line bg-inset px-2 text-xs" value={stateFilter} onChange={(e) => setParams((p) => { const n = new URLSearchParams(p); if (e.target.value) n.set("state", e.target.value); else n.delete("state"); return n; }, { replace: true })}>
              {STATES.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </div>
          {alerts.isError ? <ErrorState error={alerts.error} retry={() => void alerts.refetch()} /> : alerts.isPending ? (
            <div className="space-y-2 p-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-12" />)}</div>
          ) : items.length === 0 ? <EmptyState title="No alerts" icon={<BellRing />}>Nothing has crossed a threshold or failed reconciliation.</EmptyState> : (
            <ul className="divide-y divide-line/60">
              {items.map((a) => {
                const d = alertTitle(a);
                const isUnread = !seenAt || a.created_at > seenAt;
                const st = states.get(a.alert_id)?.state;
                return (
                  <li key={a.alert_id}>
                    <button type="button" onClick={() => setParams((p) => { const n = new URLSearchParams(p); n.set("id", a.alert_id); return n; }, { replace: true })} className={cn("flex w-full gap-3 px-4 py-2.5 text-start hover:bg-bg-2", selected?.alert_id === a.alert_id && "bg-accent-soft/40")}>
                      <span className={cn("mt-1.5 size-2 shrink-0 rounded-full", d.severity === "critical" ? "bg-danger" : d.severity === "warning" ? "bg-warn" : "bg-info")} aria-label={d.severity} />
                      <span className="min-w-0 flex-1">
                        <span className="flex items-center gap-2 text-xs"><span className="font-[580] text-fg-1">{d.kind}</span>{isUnread ? <Badge tone="accent">new</Badge> : null}{st === "resolved" ? <Badge tone="ok">resolved</Badge> : st === "acknowledged" ? <Badge tone="neutral">acknowledged</Badge> : null}<span className="ms-auto text-fg-3" title={fmtFull(a.created_at)}>{relative(a.created_at)}</span></span>
                        <span className="mt-0.5 line-clamp-2 block text-[13px] text-fg-2">{d.title}</span>
                        <span className="mt-0.5 block text-[11px] text-fg-4">{a.delivered_at ? `Delivered ${relative(a.delivered_at)}` : "Not delivered yet"}</span>
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
          <Pager offset={offset} limit={LIMIT} count={items.length} more={alerts.data?.more ?? false} loading={alerts.isFetching} onChange={(o) => setParams((p) => { const n = new URLSearchParams(p); if (o) n.set("offset", String(o)); else n.delete("offset"); return n; })} />
        </Panel>
        <div className="space-y-4">
          {selected ? <AlertDetail alert={selected} /> : null}
          <NotificationDiagnostics />
          <Thresholds />
          <Channels />
        </div>
      </div>
    </Page>
  );
}

function AlertDetail({ alert }: { alert: AlertRow }) {
  const api = useApi();
  const d = alertTitle(alert);
  const askAgent = useUi((s) => s.askAgent);
  const isAdmin = useSession().isAdmin;
  const org = useOrg();
  const client = useQueryClient();
  const deliveries = useQuery({ queryKey: [org, "notification-deliveries", alert.alert_id], queryFn: () => api.notificationDeliveries({ alert: alert.alert_id, limit: 50 }) });
  const { byId } = useAlertStates();
  const current = byId.get(alert.alert_id);
  const [action, setAction] = useState<"acknowledged" | "resolved" | null>(null);
  const change = useFinancialMutation((v: { state: "acknowledged" | "resolved"; reason: string }) => api.setAlertState(alert.alert_id, { version: current?.version ?? 0, reason: v.reason, state: v.state }), ["settings", "audit", "alerts"]);
  const rows = (deliveries.data ?? []).filter((r) => r.alert_id === alert.alert_id);
  const [redrive, setRedrive] = useState<{ channel: string } | null>(null);
  return (
    <Panel
      title={<span className="flex items-center gap-2">{d.kind}<Badge tone={d.tone}>{d.severity}</Badge></span>}
      description={fmtFull(alert.created_at)}
      actions={
        <>
          {isAdmin && current?.state !== "resolved" ? (
            <>
              {current?.state !== "acknowledged" ? <Button size="xs" variant="ghost" onClick={() => setAction("acknowledged")}>Acknowledge</Button> : null}
              <Button size="xs" variant="ghost" onClick={() => setAction("resolved")}>Resolve</Button>
            </>
          ) : null}
          <Button size="xs" variant="primary" icon={<Sparkles className="size-3" />} onClick={() => askAgent(d.question, [{ id: `alert-${alert.alert_id}`, kind: "alert", label: d.kind }])}>Open in agent</Button>
        </>
      }
    >
      <div className="space-y-3 p-4">
        <p className="text-sm text-fg-1">{d.title}</p>
        {current ? (
          <p className="text-xs text-fg-3">
            <Badge tone={current.state === "resolved" ? "ok" : "neutral"}>{current.state}</Badge> by {current.actor} · {relative(current.at)} · “{current.reason}”
          </p>
        ) : null}
        {action ? (
          <ReasonDialog
            title={action === "resolved" ? "Resolve alert" : "Acknowledge alert"}
            description={action === "resolved" ? "Marks the alert as handled. It does not change any budget or charge." : "Records that someone is looking at this alert. Deliveries already sent are unaffected."}
            confirmLabel={action === "resolved" ? "Resolve" : "Acknowledge"}
            onConfirm={(reason) => change.mutateAsync({ state: action, reason }).then(() => toast.success(action === "resolved" ? "Alert resolved" : "Alert acknowledged"))}
            onClose={() => setAction(null)}
          />
        ) : null}
        {redrive ? (
          <ReasonDialog
            title={`Redrive ${redrive.channel} delivery`}
            description="Queues one immediate delivery attempt for this alert and channel. Delivery is at least once; deduplicate on alert_id."
            confirmLabel="Queue redrive"
            onConfirm={async (reason) => {
              await api.redriveAlert(alert.alert_id, { channel: redrive.channel, reason });
              await client.invalidateQueries({ predicate: (q) => q.queryKey[0] === org && (String(q.queryKey[1]).includes("notification") || q.queryKey[1] === "records") });
              toast.success("Redrive queued");
            }}
            onClose={() => setRedrive(null)}
          />
        ) : null}
        <div>
          <div className="eyebrow mb-1">Recorded payload</div>
          <pre className="overflow-x-auto rounded-md border border-line bg-inset p-2 font-mono text-[11px] text-fg-2">{JSON.stringify(alert.payload, null, 2)}</pre>
        </div>
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-fg-3"><span>Alert <IdChip id={alert.alert_id} /></span><span>Dedup key <span className="font-mono">{alert.dedup_key}</span></span></div>
        <div>
          <div className="eyebrow mb-1">Delivery attempts</div>
          {deliveries.isPending ? <Skeleton className="h-10" /> : deliveries.isError ? <ErrorState error={deliveries.error} compact /> : rows.length === 0 ? <p className="text-xs text-fg-3">No delivery attempts recorded{alert.delivered_at ? "" : "; no channel may be configured"}.</p> : (
            <div className="overflow-x-auto rounded-md border border-line">
              <table className="w-full text-xs"><tbody>
                {rows.map((r) => (
                  <tr key={`${r.channel}-${r.attempt}`} className="border-t border-line/60 first:border-0">
                    <td className="px-2 py-1.5 font-mono">{r.channel}</td>
                    <td className="px-2 py-1.5">attempt {r.attempt}</td>
                    <td className="px-2 py-1.5">{r.sent ? <Badge tone="ok">sent</Badge> : <Badge tone="danger">failed</Badge>}{!r.sent && r.error_kind ? <span className="ms-1.5 font-mono text-[10.5px] text-fg-3">{r.error_kind}{r.status_code ? ` · ${r.status_code}` : ""}</span> : null}</td>
                    <td className="px-2 py-1.5 text-end text-fg-3">{relative(r.at_time)}{!r.sent && r.retry_at ? ` · retry ${relative(r.retry_at)}` : ""}</td>
                    <td className="px-2 py-1.5 text-end">{!r.sent && isAdmin ? <Button size="xs" variant="ghost" icon={<RotateCw className="size-3" />} onClick={() => setRedrive({ channel: r.channel })}>Redrive</Button> : null}</td>
                  </tr>
                ))}
              </tbody></table>
            </div>
          )}
        </div>
      </div>
    </Panel>
  );
}

function NotificationDiagnostics() {
  const api = useApi();
  const org = useOrg();
  const q = useQuery({ queryKey: [org, "notification-diagnostics"], queryFn: () => api.notificationDiagnostics(), retry: false, refetchInterval: 30_000 });
  const d = q.data;
  return (
    <Panel title="Delivery diagnostics" description="Retry schedule, failure categories and automatic recovery" actions={<Activity className="size-3.5 text-fg-4" />}>
      {q.isError ? <ErrorState error={q.error} compact /> : q.isPending ? <Skeleton className="m-4 h-24" /> : !d ? null : (
        <div className="space-y-3 p-4">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {[["Alerts", d.totals.alerts], ["Delivered", d.totals.delivered], ["Failed attempts", d.totals.failed_attempts], ["Pending redrives", d.totals.pending_redrives]].map(([label, value]) => (
              <div key={String(label)} className="rounded-md border border-line bg-bg-2 px-2.5 py-2">
                <div className="text-[10.5px] text-fg-3">{label}</div>
                <div className="num text-base font-[560] text-fg-1">{value}</div>
              </div>
            ))}
          </div>
          {d.deliveries.length === 0 ? <p className="text-xs text-fg-3">No delivery attempts recorded yet.</p> : (
            <ul className="divide-y divide-line/60 rounded-md border border-line">
              {d.deliveries.map((c) => (
                <li key={c.channel} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs">
                  <span className="font-mono text-fg-1">{c.channel}</span>
                  <span className="flex flex-wrap items-center gap-2 text-fg-3">
                    <span>{c.attempts} attempts</span>
                    <span className="text-ok">{c.delivered} sent</span>
                    <span className={c.failed ? "text-danger" : ""}>{c.failed} failed</span>
                    {c.terminal_failed ? <Badge tone="danger">{c.terminal_failed} terminal</Badge> : null}
                    {c.last_error ? <Badge tone="warn">{c.last_error}{c.last_status_code ? ` ${c.last_status_code}` : ""}</Badge> : null}
                    {c.next_retry ? <span>next retry {relative(c.next_retry)}</span> : null}
                  </span>
                </li>
              ))}
            </ul>
          )}
          <p className="text-[11px] text-fg-4">Failures retry with exponential backoff. Terminal failures are automatically re-queued after the cooldown when their channel is enabled; manual redrive skips the wait.</p>
        </div>
      )}
    </Panel>
  );
}

function Thresholds() {
  const settings = useRecords("settings", { q: '"resource": "Policy"', limit: 200 });
  const { byId } = useBudgetNodes();
  const rows = useMemo(() => ((settings.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "Policy"), [settings.data]);
  return (
    <Panel title="Alert thresholds" description="Per budget, as a share of the limit" actions={<Button asChild size="xs" variant="ghost"><Link to="/budgets">Edit in Budgets</Link></Button>}>
      {settings.isPending ? <Skeleton className="m-4 h-12" /> : rows.length === 0 ? <EmptyState compact title="No thresholds configured" /> : (
        <ul className="divide-y divide-line/60">
          {rows.map((r) => (
            <li key={r.target} className="flex items-center justify-between px-4 py-1.5 text-xs">
              <Link to={`/budgets?node=${r.target}`} className="hover:underline">{byId.get(r.target)?.name ?? r.target.slice(0, 8)}</Link>
              <span className="num">{String(r.configuration.threshold)}% · {String(r.configuration.failure ?? "fail_closed").replace("_", "-")}</span>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}

function Channels() {
  const api = useApi();
  const org = useOrg();
  const isAdmin = useSession().isAdmin;
  const channels = useQuery({ queryKey: [org, "channels"], queryFn: () => api.channels() });
  const client = useQueryClient();
  const [toggle, setToggle] = useState<Destination | null>(null);
  return (
    <Panel title="Delivery channels" description="Destinations are defined in the server's deployment; here they are enabled or disabled">
      {channels.isError ? <ErrorState compact error={channels.error} /> : channels.isPending ? <Skeleton className="m-4 h-12" /> : channels.data.length === 0 ? (
        <EmptyState compact title="No channels configured">The operator defines webhook and email destinations in the server's channel configuration files.</EmptyState>
      ) : (
        <ul className="divide-y divide-line/60">
          {channels.data.map((c) => (
            <li key={c.target} className="flex items-center justify-between gap-3 px-4 py-2 text-sm">
              <span className="flex min-w-0 items-center gap-2"><Webhook className="size-4 shrink-0 text-fg-3" /><span className="truncate font-mono text-[13px]">{c.target}</span></span>
              <span className="flex items-center gap-2">
                <Badge tone={c.enabled ? "ok" : "neutral"}>{c.enabled ? "enabled" : "disabled"}</Badge>
                {isAdmin ? <Button size="xs" variant="ghost" onClick={() => setToggle(c)}>{c.enabled ? "Disable" : "Enable"}</Button> : null}
              </span>
            </li>
          ))}
        </ul>
      )}
      <p className="px-4 pb-3 pt-1 text-[11px] text-fg-4">Delivery secrets and URLs never reach the browser.</p>
      {toggle ? (
        <ReasonDialog
          title={`${toggle.enabled ? "Disable" : "Enable"} ${toggle.target}`}
          description={toggle.enabled ? "Alerts stop being delivered to this destination. They remain visible here." : "Future alerts are delivered to this destination."}
          confirmLabel={toggle.enabled ? "Disable channel" : "Enable channel"}
          danger={toggle.enabled}
          onConfirm={async (reason) => {
            await api.setChannel({ version: toggle.version, reason, enabled: !toggle.enabled, target: toggle.target });
            await client.invalidateQueries({ queryKey: [org, "channels"] });
            toast.success(`Channel ${toggle.enabled ? "disabled" : "enabled"}`);
          }}
          onClose={() => setToggle(null)}
        />
      ) : null}
    </Panel>
  );
}
