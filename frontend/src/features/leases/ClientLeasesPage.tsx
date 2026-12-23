import { useT } from "@/i18n";
import type { ColumnDef } from "@tanstack/react-table";
import { TriangleAlert } from "lucide-react";
import { useMemo } from "react";
import { Link } from "react-router";
import { isApiError } from "@/api/errors";
import { useRecords } from "@/api/queries";
import type { BudgetNodeRow, ClientLeaseRow } from "@/api/types";
import { DataTable, Pager } from "@/design/DataTable";
import { IdChip, Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState, UnsupportedState } from "@/design/states";
import { nanoOrZero, sum } from "@/lib/money";
import { fmtDateTime, relative } from "@/lib/time";
import { useSearchParams } from "react-router";
import { EXPOSURE_TEXT, POLICY_LABEL, policyOf } from "../budgets/failureRules";
import { PolicyBadge } from "../budgets/FailurePolicy";

const LIMIT = 50;

/** How the lease stands. Each state keeps its own words: a reclaimed lease is uncertain money, not a release. */
export function leaseStateText(state: string, returnedAt: string | null): { label: string; tone: "ok" | "info" | "warn" | "neutral"; help: string } {
  if (state === "HELD") {
    return returnedAt
      ? { label: "Returning", tone: "info", help: "The holder asked to return the lease. The rest is released after every call it made has arrived." }
      : { label: "Active", tone: "ok", help: "The reserved amount is counted against every budget on the chain." };
  }
  if (state === "UNCERTAIN") return { label: "Reclaimed, uncertain", tone: "warn", help: "The holder went silent past the lifetime and grace period. The unused part stays counted until its facts arrive. Time alone does not release it." };
  if (state === "SETTLED_RESOLVED" || state === "SETTLED_EXACT" || state === "RELEASED") return { label: "Closed", tone: "neutral", help: "Every call was accounted for and the unused part was released." };
  return { label: state.toLowerCase().replaceAll("_", " "), tone: "neutral", help: "" };
}

export function ClientLeasesPage() {
  const t = useT();
  const [params, setParams] = useSearchParams();
  const offset = Number(params.get("offset") ?? 0) || 0;
  const leases = useRecords("client-leases", { limit: LIMIT, offset });
  const budgets = useRecords("budgets", { limit: 500 });
  const rows = useMemo(() => (leases.data?.items ?? []) as ClientLeaseRow[], [leases.data]);
  const nodes = (budgets.data?.items ?? []) as BudgetNodeRow[];
  const configured = nodes.filter((n) => policyOf(n).policy !== "fail_closed");
  const failOpen = nodes.filter((n) => policyOf(n).policy === "fail_open");

  const active = rows.filter((r) => r.state === "HELD");
  const totals = useMemo(() => ({
    outstanding: sum(rows.map((r) => nanoOrZero(r.outstanding_nano))),
    debited: sum(rows.map((r) => nanoOrZero(r.debited_nano))),
    stranded: sum(rows.map((r) => nanoOrZero(r.stranded_nano))),
  }), [rows]);

  const columns = useMemo<ColumnDef<ClientLeaseRow, unknown>[]>(() => [
    { id: "state", header: "State", accessorFn: (r) => r.state, size: 170, cell: ({ row }) => { const t = leaseStateText(row.original.state, row.original.returned_at); return <Badge tone={t.tone} title={t.help}>{t.label}</Badge>; } },
    { id: "lease", header: "Lease", accessorFn: (r) => r.lease_id, size: 140, cell: ({ row }) => <IdChip id={row.original.lease_id} /> },
    { id: "holder", header: "Holder process", accessorFn: (r) => r.holder_instance_id, size: 170, cell: ({ row }) => <span className="font-mono text-xs">{row.original.holder_instance_id}</span> },
    { id: "amount", header: "Reserved", accessorFn: (r) => nanoOrZero(r.amount_nano), size: 110, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.amount_nano)} /> },
    { id: "debited", header: "Used by calls", accessorFn: (r) => nanoOrZero(r.debited_nano), size: 110, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.debited_nano)} /> },
    { id: "outstanding", header: "Still held", accessorFn: (r) => nanoOrZero(r.outstanding_nano), size: 110, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.outstanding_nano)} className="text-held" /> },
    { id: "stranded", header: "Uncertain", accessorFn: (r) => nanoOrZero(r.stranded_nano), size: 110, meta: { align: "right" }, cell: ({ row }) => <Money nano={nanoOrZero(row.original.stranded_nano)} className="text-uncertain" /> },
    { id: "expires", header: "Expires", accessorFn: (r) => r.expires_at, size: 130, cell: ({ row }) => <span className="num text-fg-2" title={fmtDateTime(row.original.expires_at)}>{relative(row.original.expires_at)}</span> },
    { id: "renewals", header: "Renewals", accessorFn: (r) => r.renewals, size: 80, meta: { align: "right" }, cell: ({ row }) => <span className="num">{row.original.renewals}</span> },
  ], []);

  const unsupported = leases.error && isApiError(leases.error) && (leases.error.kind === "not_found" || leases.error.kind === "unsupported");

  return (
    <Page wide>
      <PageHeader
        title="Client leases"
        description="Capacity reserved in advance for one SDK process, so it can keep calling providers while UsageGate is unreachable. A lease is counted against every budget when it is granted."
      />
      {failOpen.length > 0 ? (
        <div role="alert" className="mb-4 flex items-start gap-2 rounded-lg border border-danger/40 bg-danger-soft px-4 py-3 text-sm text-danger" data-testid="fail-open-warning">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" />
          <div>
            <b className="font-[600]">{failOpen.length === 1 ? t("One budget fails open.") : t("{n} budgets fail open.", { n: failOpen.length })}</b> {t(EXPOSURE_TEXT.fail_open)}
            <div className="mt-1 text-xs">{failOpen.map((n) => <Link key={n.node_id} className="me-3 underline" to={`/budgets?node=${n.node_id}`}>{n.name}</Link>)}</div>
          </div>
        </div>
      ) : null}

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        {([
          ["Active leases", String(active.length), "On this page"],
          ["Still held", null, "Counted, not yet used", totals.outstanding, "text-held"],
          ["Used by calls", null, "Moved to each call's own accounting", totals.debited, ""],
          ["Uncertain", null, "Left behind by reclaimed leases", totals.stranded, "text-uncertain"],
        ] as [string, string | null, string, bigint?, string?][]).map(([label, text, sub, amount, tone]) => (
          <div key={label} className="rounded-lg border border-line bg-bg-1 px-4 py-3">
            <div className="text-xs text-fg-3">{t(label)}</div>
            <div className={`mt-0.5 text-xl font-[560] ${tone ?? ""}`}>{text ?? <Money nano={amount} digits={2} />}</div>
            <div className="text-[11px] text-fg-4">{t(sub)}</div>
          </div>
        ))}
      </div>

      <Panel title="Leases" description="One row per lease. A lease and the calls that spend from it are counted once." bodyClassName="flex flex-col">
        {unsupported ? (
          <UnsupportedState gap="G-VERSION">This server does not list client leases. Upgrade UsageGate to the version that implements ADR-0023.</UnsupportedState>
        ) : leases.error ? (
          <ErrorState error={leases.error} retry={() => void leases.refetch()} />
        ) : (
          <>
            <DataTable
              label="Client leases"
              data={rows}
              columns={columns}
              loading={leases.isPending}
              rowId={(r) => r.lease_id}
              empty={<EmptyState compact title="No client leases">No budget on this server uses the client lease policy yet, or no SDK process has asked for one. Set the policy on a budget to allow leases.</EmptyState>}
              mobileRow={(r) => { const t = leaseStateText(r.state, r.returned_at); return (
                <div className="space-y-1 px-3 py-2 text-xs">
                  <div className="flex items-center justify-between"><Badge tone={t.tone}>{t.label}</Badge><span className="font-mono text-fg-3">{r.lease_id.slice(0, 8)}</span></div>
                  <div className="font-mono text-fg-2">{r.holder_instance_id}</div>
                  <div className="flex justify-between"><span className="text-fg-3">Reserved</span><Money nano={nanoOrZero(r.amount_nano)} /></div>
                  <div className="flex justify-between"><span className="text-fg-3">Still held</span><Money nano={nanoOrZero(r.outstanding_nano)} className="text-held" /></div>
                  {nanoOrZero(r.stranded_nano) > 0n ? <div className="flex justify-between"><span className="text-fg-3">Uncertain</span><Money nano={nanoOrZero(r.stranded_nano)} className="text-uncertain" /></div> : null}
                </div>
              ); }}
              footer={<Pager offset={offset} limit={LIMIT} count={rows.length} more={leases.data?.more ?? false} loading={leases.isFetching} onChange={(o) => setParams(o ? { offset: String(o) } : {})} />}
            />
          </>
        )}
      </Panel>

      <Panel className="mt-4" title="Budgets with a non-default policy" description="Budgets that are not fail closed. The strictest policy on a call's chain always applies.">
        {configured.length === 0 ? <EmptyState compact title="Every budget fails closed">This is the default. No call is sent without admission.</EmptyState> : (
          <ul className="divide-y divide-line/70">
            {configured.map((n) => { const p = policyOf(n); return (
              <li key={n.node_id} className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 text-sm">
                <span className="flex items-center gap-2"><Link className="font-[520] text-fg-1 hover:underline" to={`/budgets?node=${n.node_id}`}>{n.name}</Link><PolicyBadge policy={p.policy} /></span>
                <span className="text-xs text-fg-3">{p.policy === "client_lease" && p.leaseAmount !== null ? <>lease <Money nano={p.leaseAmount} /> · {p.leaseTtl} s · {p.leaseMaxPercent}% of headroom</> : POLICY_LABEL[p.policy]}</span>
              </li>
            ); })}
          </ul>
        )}
      </Panel>
    </Page>
  );
}
