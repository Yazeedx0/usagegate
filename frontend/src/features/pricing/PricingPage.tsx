import { ArrowRight, BadgeCheck, Ban, History, RefreshCw, Search } from "lucide-react";
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { describeError } from "@/api/errors";
import { useFinancialMutation, useRecords } from "@/api/queries";
import type { AuditRow } from "@/api/types";
import { useSession } from "@/auth/session";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Modal } from "@/design/overlay";
import { Button, Field, Input, Segmented, Skeleton } from "@/design/primitives";
import { Badge, type Tone } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { fmtDate, fmtFull, relative } from "@/lib/time";
import { ReasonDialog } from "../shared/ReasonDialog";
import { JobStatus } from "../shared/jobs";
import { currentRules, diffCatalogs, parseCatalog, perMillion, type CatalogRow, type PriceRule } from "./catalog";

const VERIFICATION: Record<string, { label: string; tone: Tone; help: string }> = {
  verified: { label: "Verified", tone: "ok", help: "Checked against the provider's published pricing." },
  upstream_verified: { label: "Verified", tone: "ok", help: "Verified by the upstream catalog maintainer." },
  upstream_unverified: { label: "Upstream", tone: "neutral", help: "Declared by the upstream catalog, not independently verified." },
  organization_override: { label: "Override", tone: "info", help: "Set by your organization; overrides the upstream price." },
  assumption: { label: "Assumption", tone: "warn", help: "An assumed price. Review before relying on it." },
};

export function PricingPage() {
  const rows = useRecords("settings", { q: "snapshot", limit: 50 });
  const { isAdmin } = useSession();
  const [search, setSearch] = useState("");
  const [showHistory, setShowHistory] = useState(false);
  const [layer, setLayer] = useState<string>("");
  const [approving, setApproving] = useState<CatalogRow | null>(null);
  const [rejecting, setRejecting] = useState<CatalogRow | null>(null);
  const [syncJob, setSyncJob] = useState<string | null>(null);
  const api = useApi();
  const rejected = useRecords("settings", { q: '"resource": "rejected"', limit: 200 });
  const rejectedDigests = useMemo(() => new Set(((rejected.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "rejected").map((r) => r.target)), [rejected.data]);
  const reject = useFinancialMutation((v: { digest: string; reason: string }) => api.rejectCatalog(v.digest, { version: 0, reason: v.reason }), ["settings", "audit"]);
  const sync = useFinancialMutation(() => api.syncPricing(), []);
  const catalogs = useMemo(() => ((rows.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "active" || r.resource === "candidate").map(parseCatalog), [rows.data]);
  const active = catalogs.filter((c) => c.kind === "active");
  const activeFingerprints = new Set(active.map((a) => String(a.row.configuration.fingerprint ?? "")));
  // A candidate stays in the settings history after it is activated or rejected; only pending ones are shown.
  const candidates = catalogs.filter((c) => c.kind === "candidate" && !rejectedDigests.has(c.row.target) && !activeFingerprints.has(c.row.target));
  const layers = active.map((c) => c.row.target);
  const shown = active.find((c) => c.row.target === (layer || layers[0]));
  const rules = (showHistory ? shown?.snapshot?.rules ?? [] : currentRules(shown?.snapshot ?? null))
    .filter((r) => !search || `${r.provider} ${r.model} ${r.dimension}`.toLowerCase().includes(search.toLowerCase()))
    .sort((a, b) => a.provider.localeCompare(b.provider) || a.model.localeCompare(b.model) || a.dimension.localeCompare(b.dimension) || a.effective.start.localeCompare(b.effective.start));

  return (
    <Page wide>
      <PageHeader
        title="Pricing"
        description="Versioned price catalogs. Historical charges keep the catalog version they were priced with; a new catalog only affects requests settled after activation."
        actions={isAdmin ? <Button size="sm" variant="outline" icon={<RefreshCw className="size-3.5" />} loading={sync.isPending} onClick={() => sync.mutate(undefined, { onSuccess: (id) => setSyncJob(id), onError: (e) => toast.error(describeError(e)) })}>Check for price updates</Button> : null}
      />
      {syncJob ? <div className="mb-4"><JobStatus id={syncJob} label="Price catalog sync. A changed catalog appears below as a candidate for review; nothing is activated automatically." /></div> : null}
      {rows.isError ? <ErrorState error={rows.error} retry={() => void rows.refetch()} /> : null}
      {candidates.length ? (
        <div className="mb-4 space-y-3">
          {candidates.map((c) => <CandidateCard key={c.row.target} candidate={c} active={active.find((a) => a.row.target === (c.row.configuration.layer as string)) ?? active[0]} canApprove={isAdmin} onApprove={() => setApproving(c)} onReject={() => setRejecting(c)} />)}
        </div>
      ) : null}
      <Panel bodyClassName="flex flex-col">
        <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2.5">
          {layers.length > 1 ? <Segmented label="Catalog layer" value={layer || layers[0]!} onChange={setLayer} options={layers.map((l) => ({ value: l, label: l }))} /> : null}
          {shown?.snapshot ? (
            <span className="text-xs text-fg-3">Active <span className="font-mono text-fg-1">{shown.snapshot.version}</span> · {shown.snapshot.rules.length} rules · activated {relative(shown.row.changed_at)} by {shown.row.actor}</span>
          ) : null}
          <span className="ms-auto flex items-center gap-2">
            <Button size="sm" variant={showHistory ? "secondary" : "ghost"} icon={<History className="size-3.5" />} aria-pressed={showHistory} onClick={() => setShowHistory((h) => !h)}>Include history</Button>
            <Input aria-label="Filter prices" className="w-56" leading={<Search className="size-3.5" />} value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Provider, model, dimension" />
          </span>
        </div>
        {rows.isPending ? <div className="space-y-2 p-4">{[0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className="h-7" />)}</div> : !shown ? (
          <EmptyState title="No active price catalog">Without prices, usage is held as unpriced rather than charged at zero.</EmptyState>
        ) : (
          <div className="max-h-[640px] overflow-auto" tabIndex={0} role="region" aria-label="Price rules">
            <table className="w-full min-w-[860px] text-[13px]">
              <thead className="sticky top-0 bg-bg-1"><tr className="border-b border-line text-xs text-fg-3"><th className="px-4 py-2 text-start font-[550]">Provider · model</th><th className="px-3 py-2 text-start font-[550]">Dimension</th><th className="px-3 py-2 text-end font-[550]">Per 1M units</th><th className="px-3 py-2 text-start font-[550]">Effective</th><th className="px-3 py-2 text-start font-[550]">Provenance</th><th className="px-4 py-2 text-start font-[550]">Rule</th></tr></thead>
              <tbody>
                {rules.map((r) => <RuleRow key={r.rule_id + r.effective.start} r={r} />)}
              </tbody>
            </table>
            {rules.length === 0 ? <EmptyState compact title="No rules match" /> : null}
          </div>
        )}
        {shown?.snapshot?.sources.length ? (
          <div className="border-t border-line px-4 py-2 text-[11px] text-fg-3">Sources: {shown.snapshot.sources.map((s) => `${s.name}${s.revision ? ` (rev ${s.revision})` : ""}${s.license ? `, ${s.license}` : ""}`).join(" · ")} · fingerprint <span className="font-mono">{shown.snapshot.fingerprint.slice(0, 22)}…</span></div>
        ) : null}
      </Panel>
      {rejecting ? (
        <ReasonDialog
          title="Reject candidate catalog"
          description="The candidate is recorded as rejected and can no longer be activated. The active catalog and all historical charges are unchanged."
          confirmLabel="Reject candidate"
          danger
          onConfirm={(reason) => reject.mutateAsync({ digest: rejecting.row.target, reason }).then(() => toast.success("Candidate rejected"))}
          onClose={() => setRejecting(null)}
        >
          <p className="font-mono text-xs text-fg-2">{rejecting.snapshot?.version ?? rejecting.row.target}</p>
        </ReasonDialog>
      ) : null}
      {approving ? <ApproveDialog candidate={approving} active={active.find((a) => a.row.target === (approving.row.configuration.layer as string))} onClose={() => setApproving(null)} /> : null}
    </Page>
  );
}

function RuleRow({ r }: { r: PriceRule }) {
  const v = VERIFICATION[r.provenance?.verification ?? ""] ?? { label: r.provenance?.verification ?? "unknown", tone: "neutral" as Tone, help: "" };
  const expired = r.effective.end && Date.parse(r.effective.end) <= Date.now();
  return (
    <tr className={cn("border-b border-line/60", expired && "text-fg-3")}>
      <td className="px-4 py-1.5"><span className="text-fg-3">{r.provider}</span> <span className="font-mono text-[12.5px]">{r.model}</span></td>
      <td className="px-3 py-1.5 font-mono text-xs">{r.dimension}</td>
      <td className="num px-3 py-1.5 text-end">{perMillion(r)}</td>
      <td className="px-3 py-1.5 text-xs">{fmtDate(r.effective.start)} → {r.effective.end ? fmtDate(r.effective.end) : <span className="text-fg-3">open</span>}{expired ? <Badge className="ms-1.5">superseded</Badge> : null}</td>
      <td className="px-3 py-1.5"><Badge tone={v.tone} title={v.help}>{v.label}</Badge></td>
      <td className="max-w-[200px] truncate px-4 py-1.5 font-mono text-[11px] text-fg-3" title={r.rule_id}>{r.rule_id}</td>
    </tr>
  );
}

function CandidateCard({ candidate, active, canApprove, onApprove, onReject }: { candidate: CatalogRow; active?: CatalogRow; canApprove: boolean; onApprove: () => void; onReject: () => void }) {
  const diff = diffCatalogs(active?.snapshot ?? null, candidate.snapshot);
  return (
    <Panel
      title={<span className="flex items-center gap-2">Candidate catalog <span className="font-mono text-xs text-fg-2">{candidate.snapshot?.version ?? candidate.row.target.slice(0, 16)}</span><Badge tone="warn">awaiting approval</Badge></span>}
      description={<>Staged {relative(candidate.row.changed_at)} by {candidate.row.actor} · {candidate.row.reason}</>}
      actions={canApprove ? <><Button size="sm" variant="ghost" icon={<Ban className="size-3.5" />} onClick={onReject}>Reject</Button><Button size="sm" variant="primary" icon={<BadgeCheck className="size-3.5" />} onClick={onApprove}>Review and activate</Button></> : null}
    >
      <div className="grid grid-cols-1 gap-4 p-4 lg:grid-cols-2">
        <div>
          <div className="eyebrow mb-1.5">Price changes versus active</div>
          {diff.length === 0 ? <p className="text-xs text-fg-3">No current price differs.</p> : (
            <table className="w-full text-xs"><tbody>
              {diff.map((d) => (
                <tr key={d.key} className="border-t border-line/60">
                  <td className="py-1 font-mono">{d.key}</td>
                  <td className="num py-1 text-end text-fg-3">{d.before ? perMillion(d.before) : "—"}</td>
                  <td className="px-1 text-fg-4"><ArrowRight className="size-3" /></td>
                  <td className="num py-1 text-end font-[560]">{d.after ? perMillion(d.after) : <span className="text-danger">removed</span>}</td>
                </tr>
              ))}
            </tbody></table>
          )}
        </div>
        <div>
          <div className="eyebrow mb-1.5">Server findings</div>
          {candidate.changes.length === 0 ? <p className="text-xs text-fg-3">None reported.</p> : (
            <ul className="space-y-1 text-xs">
              {candidate.changes.map(([what, why, ok], i) => (
                <li key={i} className={cn("rounded border px-2 py-1", ok ? "border-line text-fg-2" : "border-warn/30 bg-warn-soft text-warn")}><span className="font-mono">{what}</span> · {why}</li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </Panel>
  );
}

function ApproveDialog({ candidate, active, onClose }: { candidate: CatalogRow; active?: CatalogRow; onClose: () => void }) {
  const api = useApi();
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const m = useFinancialMutation(() => api.approveCatalog(candidate.row.target, { version: active?.row.version ?? 0, reason: reason.trim() }), ["settings", "audit"]);
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="Activate price catalog" description="Applies to requests settled after activation. Already-settled charges keep their recorded prices.">
      <div className="space-y-3 text-sm">
        <p className="text-xs text-fg-2">Replace <span className="font-mono">{active?.snapshot?.version ?? "none"}</span> with <span className="font-mono">{candidate.snapshot?.version}</span> ({candidate.snapshot?.rules.length} rules). The server validates the catalog layers together and rejects incompatible pairs.</p>
        <p className="text-[11px] text-fg-3">Last active change: {active ? fmtFull(active.row.changed_at) : "never"}.</p>
        <Field label="Reason" htmlFor="ap-r"><Input id="ap-r" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Provider price update reviewed against published pricing" /></Field>
        {error ? <p role="alert" className="text-xs text-danger">{error}</p> : null}
        <div className="flex justify-end gap-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" disabled={reason.trim().length < 3} loading={m.isPending} onClick={() => m.mutate(undefined, { onSuccess: () => { toast.success("Catalog activated"); onClose(); }, onError: (e) => setError(describeError(e)) })}>Activate</Button></div>
      </div>
    </Modal>
  );
}
