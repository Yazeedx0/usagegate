import { CheckCircle2, CircleAlert, CloudDownload, FileUp, Plus, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { describeError } from "@/api/errors";
import { useFinancialMutation, useRecords } from "@/api/queries";
import type { AuditRow, BillingSource, JobRow } from "@/api/types";
import { useSession } from "@/auth/session";
import { EChart } from "@/charts/EChart";
import { axisCommon, tooltipBase, tooltipHtml, useChartTheme } from "@/charts/theme";
import { IdChip, KeyValue, Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Modal } from "@/design/overlay";
import { Button, Field, Input, Skeleton } from "@/design/primitives";
import { Badge, type Tone } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { providerName } from "@/lib/provider";
import { formatUsd, nanoOrZero, parseUsdInput, sum, toChartValue } from "@/lib/money";
import { fmtFull, relative } from "@/lib/time";
import { useUi } from "@/state/ui";
import { ReasonDialog } from "../shared/ReasonDialog";
import { JobStatus } from "../shared/jobs";

interface Recon {
  row: AuditRow;
  provider: string;
  day: string;
  outcome: string;
  certain: bigint;
  delta: bigint;
  adjustment: bigint;
  unresolved: bigint;
  provisional: bigint;
  invoice: bigint;
  journal: string | null;
  lines: { nano: bigint; credit: boolean; source_id: string }[];
  complete: boolean;
  exclusive: boolean;
}

const OUTCOME: Record<string, { label: string; tone: Tone }> = {
  matched: { label: "Matched", tone: "ok" },
  provider_higher: { label: "Provider higher", tone: "warn" },
  provider_lower: { label: "Provider lower", tone: "info" },
  incomplete: { label: "Incomplete evidence", tone: "neutral" },
};

function parse(row: AuditRow): Recon {
  const c = row.configuration as Record<string, unknown>;
  const ev = (c.evidence ?? {}) as { lines?: { nano: number | string; credit: boolean; source_id: string }[]; complete?: boolean; exclusive?: boolean };
  const lines = (ev.lines ?? []).map((l) => ({ nano: nanoOrZero(l.nano as string), credit: l.credit, source_id: l.source_id }));
  const [provider = "", day = ""] = row.target.split("/");
  return {
    row, provider, day, outcome: String(c.outcome ?? "incomplete"),
    certain: nanoOrZero(c.certain as string), delta: nanoOrZero(c.delta as string), adjustment: nanoOrZero(c.adjustment as string),
    unresolved: nanoOrZero(c.unresolved as string), provisional: nanoOrZero(c.provisional as string),
    invoice: sum(lines.map((l) => (l.credit ? -l.nano : l.nano))), journal: (c.journal as string | null) ?? null, lines,
    complete: Boolean(ev.complete), exclusive: Boolean(ev.exclusive),
  };
}

export function ReconciliationPage() {
  const settings = useRecords("settings", { q: '"resource": "reconciliation"', limit: 200 });
  const accounts = useRecords("settings", { q: '"resource": "Account"', limit: 100 });
  const jobs = useRecords("jobs", { limit: 30 }, { refetchInterval: 15_000 });
  const [params, setParams] = useSearchParams();
  const [importing, setImporting] = useState(false);
  const [fetching, setFetching] = useState(false);
  const [pullJob, setPullJob] = useState<string | null>(null);
  const [accountEdit, setAccountEdit] = useState<AuditRow | null | false>(false);
  const { isAdmin } = useSession();
  const recons = useMemo(() => ((settings.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "reconciliation").map(parse).sort((a, b) => b.day.localeCompare(a.day)), [settings.data]);
  const accountRows = ((accounts.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "Account");
  const selected = recons.find((r) => r.row.target === params.get("target")) ?? recons[0];
  const providers = [...new Set(recons.map((r) => r.provider))].sort();
  const billingJobs = ((jobs.data?.items ?? []) as JobRow[]).filter((j) => /billing|reconcil|catalog|invoice/i.test(j.kind));

  return (
    <Page wide>
      <PageHeader
        title="Reconciliation"
        description="Compare provider billing evidence with internally confirmed spend, per provider account and day. Differences become organization-level adjustments; aggregate invoices are never allocated to customers or requests."
        actions={isAdmin ? (
          <>
            <Button size="sm" variant="outline" icon={<CloudDownload className="size-3.5" />} disabled={!accountRows.length} title={accountRows.length ? undefined : "Add a billing account first"} onClick={() => setFetching(true)}>Fetch provider report</Button>
            <Button size="sm" variant="primary" icon={<FileUp className="size-3.5" />} disabled={!accountRows.length} title={accountRows.length ? undefined : "Add a billing account first"} onClick={() => setImporting(true)}>Import billing evidence</Button>
          </>
        ) : null}
      />
      {pullJob ? <div className="mb-4"><JobStatus id={pullJob} label="Provider billing report import. The server reconciles the day when the report is complete." /></div> : null}
      <div className="mb-4 grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
        {providers.length === 0 && !settings.isPending ? <div className="text-xs text-fg-3 md:col-span-4">No reconciliations yet.</div> : null}
        {providers.map((p) => {
          const rs = recons.filter((r) => r.provider === p);
          const net = sum(rs.map((r) => r.adjustment));
          const open = rs.filter((r) => r.outcome !== "matched").length;
          return (
            <div key={p} className="rounded-lg border border-line bg-bg-1 px-4 py-3">
              <div className="flex items-center justify-between"><span className="text-sm font-[600]">{providerName(p)}</span>{open ? <Badge tone="warn">{open} differ</Badge> : <Badge tone="ok" icon={<CheckCircle2 />}>matched</Badge>}</div>
              <div className="mt-2 text-xs text-fg-3">Net adjustments</div>
              <Money nano={net} signed className={cn("text-lg font-[560]", net > 0n ? "text-warn" : net < 0n ? "text-info" : "")} />
              <div className="text-[11px] text-fg-4">{rs.length} provider-day{rs.length === 1 ? "" : "s"} · last {rs[0]?.day}</div>
            </div>
          );
        })}
      </div>
      <div className="grid grid-cols-1 items-start gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
        <Panel title="Reconciled provider-days" bodyClassName="overflow-x-auto">
          {settings.isError ? <ErrorState error={settings.error} retry={() => void settings.refetch()} /> : settings.isPending ? <div className="space-y-2 p-4">{[0, 1, 2].map((i) => <Skeleton key={i} className="h-8" />)}</div> : recons.length === 0 ? (
            <EmptyState title="No billing evidence imported">Import a provider's daily billing export to compare it with confirmed spend.</EmptyState>
          ) : (
            <table className="w-full text-[13px]">
              <thead><tr className="border-b border-line text-xs text-fg-3"><th className="px-4 py-2 text-start font-[550]">Provider · day</th><th className="px-3 py-2 text-start font-[550]">Outcome</th><th className="px-3 py-2 text-end font-[550]">Internal</th><th className="px-3 py-2 text-end font-[550]">Provider</th><th className="px-4 py-2 text-end font-[550]">Difference</th></tr></thead>
              <tbody>
                {recons.map((r) => (
                  <tr key={r.row.target} tabIndex={0} aria-selected={selected?.row.target === r.row.target} onClick={() => setParams({ target: r.row.target }, { replace: true })} onKeyDown={(e) => e.key === "Enter" && setParams({ target: r.row.target }, { replace: true })} className={cn("cursor-pointer border-b border-line/60 outline-none hover:bg-bg-2 focus-visible:bg-bg-2", selected?.row.target === r.row.target && "bg-accent-soft/40")}>
                    <td className="px-4 py-2"><span>{providerName(r.provider)}</span> <span className="num text-fg-3">{r.day}</span></td>
                    <td className="px-3 py-2"><Badge tone={OUTCOME[r.outcome]?.tone ?? "neutral"}>{OUTCOME[r.outcome]?.label ?? r.outcome}</Badge></td>
                    <td className="px-3 py-2 text-end"><Money nano={r.certain} /></td>
                    <td className="px-3 py-2 text-end"><Money nano={r.invoice} /></td>
                    <td className={cn("px-4 py-2 text-end", r.delta > 0n ? "text-warn" : r.delta < 0n ? "text-info" : "text-fg-3")}><Money nano={r.delta} signed /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
        {selected ? <ReconDetail r={selected} /> : <Panel><EmptyState title="Select a provider-day" /></Panel>}
      </div>
      <div className="mt-4 grid grid-cols-1 gap-4 xl:grid-cols-2">
        <Panel title="Billing accounts" description="Maps a provider billing account to its timezone and settlement delay" actions={isAdmin ? <Button size="xs" variant="ghost" icon={<Plus className="size-3" />} onClick={() => setAccountEdit(null)}>Add account</Button> : null}>
          {accounts.isPending ? <Skeleton className="m-4 h-12" /> : accountRows.length === 0 ? <EmptyState compact title="No billing accounts">Add one to import billing evidence.</EmptyState> : (
            <ul className="divide-y divide-line/60">
              {accountRows.map((a) => (
                <li key={a.target} className="flex items-center justify-between gap-3 px-4 py-2 text-xs">
                  <div className="min-w-0"><div className="font-[540] text-fg-1">{providerName(String(a.configuration.provider))} <span className="font-mono text-fg-3">{String(a.configuration.external_id)}</span></div><div className="text-fg-3">{String(a.configuration.timezone)} · final after {String(a.configuration.delay_hours)}h · v{a.version}</div></div>
                  {isAdmin ? <Button size="xs" variant="ghost" onClick={() => setAccountEdit(a)}>Edit</Button> : null}
                </li>
              ))}
            </ul>
          )}
        </Panel>
        <Panel title="Billing jobs" description="Background sync and import jobs, refreshed every 15 s">
          {jobs.isError ? <ErrorState error={jobs.error} compact /> : jobs.isPending ? <Skeleton className="m-4 h-12" /> : billingJobs.length === 0 ? <EmptyState compact title="No billing jobs recorded" /> : (
            <ul className="divide-y divide-line/60">
              {billingJobs.map((j) => (
                <li key={j.id} className="flex items-center justify-between gap-3 px-4 py-2 text-xs">
                  <div><div className="font-mono text-fg-1">{j.kind}</div><div className="text-fg-3">{j.actor} · attempt {j.attempts} · {relative(j.updated)}</div></div>
                  <Badge tone={j.status === "failed" ? "danger" : j.status === "done" ? "ok" : j.status === "running" ? "accent" : "neutral"}>{j.status}</Badge>
                </li>
              ))}
            </ul>
          )}
        </Panel>
      </div>
      {fetching ? <FetchReportDialog accounts={accountRows} onClose={() => setFetching(false)} onStarted={setPullJob} /> : null}
      {importing ? <ImportDialog accounts={accountRows} existing={recons} onClose={() => setImporting(false)} /> : null}
      {accountEdit !== false ? <AccountDialog row={accountEdit} onClose={() => setAccountEdit(false)} /> : null}
    </Page>
  );
}

function ReconDetail({ r }: { r: Recon }) {
  const theme = useChartTheme();
  const askAgent = useUi((s) => s.askAgent);
  const steps = [
    { label: "Internal confirmed", value: r.certain, kind: "total" as const },
    { label: "Difference", value: r.delta, kind: "delta" as const },
    { label: "Provider billed", value: r.invoice, kind: "total" as const },
  ];
  const base = [0n, r.delta >= 0n ? r.certain : r.certain + r.delta, 0n];
  const option = {
    grid: { left: 64, right: 16, top: 16, bottom: 28 },
    tooltip: { ...tooltipBase(theme), trigger: "axis", axisPointer: { type: "shadow" }, formatter: (ps: { dataIndex: number }[]) => { const s = steps[ps[0]?.dataIndex ?? 0]!; return tooltipHtml(s.label, [{ label: "Amount", value: formatUsd(s.value, { signed: s.kind === "delta" }), strong: true }]); } },
    xAxis: { ...axisCommon(theme), type: "category", data: steps.map((s) => s.label) },
    yAxis: { ...axisCommon(theme), type: "value", axisLabel: { ...axisCommon(theme).axisLabel, formatter: (v: number) => `$${v}` } },
    series: [
      { type: "bar", stack: "w", silent: true, itemStyle: { color: "transparent" }, data: base.map((b) => toChartValue(b)) },
      { type: "bar", stack: "w", barWidth: 44, itemStyle: { borderRadius: 4 }, data: steps.map((s) => ({ value: toChartValue(s.kind === "delta" ? (s.value < 0n ? -s.value : s.value) : s.value), itemStyle: { color: s.kind === "delta" ? (s.value >= 0n ? theme.warn : theme.held) : s.label.startsWith("Internal") ? theme.confirmed : theme.text3 } })) },
    ],
  };
  return (
    <Panel
      title={`${providerName(r.provider)} · ${r.day}`}
      description={<>Recorded {relative(r.row.changed_at)} by {r.row.actor} · revision v{r.row.version}</>}
      actions={<Button size="xs" variant="ghost" onClick={() => askAgent(`Explain the ${r.provider} billing difference on ${r.day}.`)}>Ask agent</Button>}
    >
      <div className="p-3"><EChart ariaLabel={`Waterfall from internal confirmed spend to provider billed amount for ${r.provider} on ${r.day}`} option={option} height={220} /></div>
      <div className="space-y-3 border-t border-line p-4">
        <KeyValue cols={2} items={[
          ["Outcome", <Badge tone={OUTCOME[r.outcome]?.tone ?? "neutral"}>{OUTCOME[r.outcome]?.label ?? r.outcome}</Badge>],
          ["Adjustment posted", <Money nano={r.adjustment} signed />],
          ["Unresolved exposure in scope", <Money nano={r.unresolved} />],
          ["Provisional in scope", <Money nano={r.provisional} />],
          ["Evidence", `${r.complete ? "complete" : "partial"}, ${r.exclusive ? "exclusive" : "non-exclusive"}`],
          ["Adjustment journal", r.journal ? <Link to={`/ledger?q=${r.journal}`} className="font-mono text-xs text-accent hover:underline">{r.journal.slice(0, 8)}…</Link> : <span className="text-fg-3">none</span>],
        ]} />
        <div>
          <div className="eyebrow mb-1">Evidence lines</div>
          <table className="w-full text-xs"><tbody>
            {r.lines.map((l) => <tr key={l.source_id} className="border-t border-line/60"><td className="py-1 font-mono">{l.source_id}</td><td className="py-1 text-fg-3">{l.credit ? "credit" : "charge"}</td><td className="py-1 text-end"><Money nano={l.credit ? -l.nano : l.nano} /></td></tr>)}
          </tbody></table>
        </div>
        <p className="flex gap-2 text-[11px] text-fg-3"><CircleAlert className="mt-px size-3.5 shrink-0" />The difference is posted as one E3 adjustment to the organization. It is not attributed to any customer, project or request, because aggregate billing cannot prove which requests caused it.</p>
        {r.unresolved > 0n ? <p className="text-[11px] text-warn">Uncertain exposure in this window was not resolved by this evidence; it stays uncertain until request-level evidence arrives.</p> : null}
      </div>
    </Panel>
  );
}

interface LineDraft { id: string; source: string; amount: string; credit: boolean }

/** Which report sources the server accepts for an account's provider (backend/jobs.py validate_source). */
const SOURCES: { value: BillingSource; label: string; providers: string[] | null; utc: boolean }[] = [
  { value: "openai", label: "OpenAI usage API", providers: ["openai"], utc: true },
  { value: "anthropic", label: "Anthropic usage API", providers: ["anthropic"], utc: true },
  { value: "bigquery", label: "Google Cloud billing (BigQuery)", providers: ["google"], utc: true },
  { value: "google_export", label: "Google billing export file", providers: ["google"], utc: true },
  { value: "aws", label: "AWS cost report", providers: ["bedrock"], utc: true },
  { value: "csv", label: "CSV file on the server", providers: null, utc: false },
];

function FetchReportDialog({ accounts, onClose, onStarted }: { accounts: AuditRow[]; onClose: () => void; onStarted: (job: string) => void }) {
  const api = useApi();
  const [account, setAccount] = useState(accounts[0]?.target ?? "");
  const config = accounts.find((a) => a.target === account)?.configuration ?? {};
  const provider = String(config.provider ?? "");
  const options = SOURCES.filter((o) => !o.providers || o.providers.includes(provider));
  const [source, setSource] = useState<BillingSource>(options[0]?.value ?? "csv");
  const [day, setDay] = useState(new Date(Date.now() - 2 * 86_400_000).toISOString().slice(0, 10));
  const [revision, setRevision] = useState("1");
  const [attested, setAttested] = useState(false);
  const chosen = SOURCES.find((o) => o.value === source);
  const tzProblem = chosen?.utc && String(config.timezone ?? "UTC") !== "UTC";
  const valid = !!account && options.some((o) => o.value === source) && /^\d{4}-\d\d-\d\d$/.test(day) && revision.trim().length >= 1 && revision.trim().length <= 128 && attested && !tzProblem;
  return (
    <ReasonDialog
      title="Fetch provider billing report"
      description="Queues a background job on the server. Provider credentials and report files stay on the server; the browser never sees them."
      confirmLabel="Queue import"
      disabled={!valid}
      onConfirm={async (reason) => {
        const id = await api.importBilling({ version: 0, reason, account, day, source, revision: revision.trim(), exclusive: true, complete: true });
        onStarted(id);
        toast.success("Import queued");
      }}
      onClose={onClose}
    >
      <div className="grid grid-cols-2 gap-3">
        <Field label="Billing account" htmlFor="fr-acct">
          <select id="fr-acct" className="h-8 w-full rounded-md border border-line bg-inset px-2 text-sm" value={account} onChange={(e) => { setAccount(e.target.value); setSource(SOURCES.find((o) => !o.providers || o.providers.includes(String(accounts.find((a) => a.target === e.target.value)?.configuration.provider ?? "")))?.value ?? "csv"); }}>
            {accounts.map((a) => <option key={a.target} value={a.target}>{String(a.configuration.provider)} · {String(a.configuration.external_id ?? a.target.slice(0, 8))}</option>)}
          </select>
        </Field>
        <Field label="Source" htmlFor="fr-src">
          <select id="fr-src" className="h-8 w-full rounded-md border border-line bg-inset px-2 text-sm" value={source} onChange={(e) => setSource(e.target.value as BillingSource)}>
            {options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
        </Field>
        <Field label="Billing day" htmlFor="fr-day" hint={`In the account's time zone (${String(config.timezone ?? "UTC")})`}><Input id="fr-day" type="date" value={day} onChange={(e) => setDay(e.target.value)} /></Field>
        <Field label="Report revision" htmlFor="fr-rev" hint="Bump it when the provider restates the day"><Input id="fr-rev" value={revision} onChange={(e) => setRevision(e.target.value)} maxLength={128} /></Field>
      </div>
      {tzProblem ? <p role="alert" className="text-xs text-danger">Provider API reports are in UTC; this account is configured for {String(config.timezone)}. Use a CSV export or change the account's time zone.</p> : null}
      <label className="flex items-start gap-2 text-xs text-fg-2">
        <input type="checkbox" className="mt-0.5" checked={attested} onChange={(e) => setAttested(e.target.checked)} />
        <span>I attest that this report is <b>complete</b> for the day and <b>exclusive</b> to this account. The server requires both before it posts an adjustment.</span>
      </label>
    </ReasonDialog>
  );
}

function ImportDialog({ accounts, existing, onClose }: { accounts: AuditRow[]; existing: Recon[]; onClose: () => void }) {
  const api = useApi();
  const [account, setAccount] = useState(accounts[0]?.target ?? "");
  const [day, setDay] = useState(new Date(Date.now() - 2 * 86_400_000).toISOString().slice(0, 10));
  const [revision, setRevision] = useState("");
  const [lines, setLines] = useState<LineDraft[]>([{ id: crypto.randomUUID(), source: "", amount: "", credit: false }]);
  const [complete, setComplete] = useState(true);
  const [exclusive, setExclusive] = useState(true);
  const [gross, setGross] = useState(false);
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const acct = accounts.find((a) => a.target === account);
  const provider = String(acct?.configuration.provider ?? "");
  const prior = existing.find((r) => r.row.target === `${provider}/${day}`);
  const parsed = lines.map((l) => ({ ...l, nano: parseUsdInput(l.amount) }));
  const valid = account && day && revision.trim() && reason.trim().length >= 3 && parsed.every((l) => l.source.trim() && l.nano !== null && l.nano >= 0n) && new Set(parsed.map((l) => l.source.trim())).size === parsed.length;
  const total = sum(parsed.map((l) => (l.nano ?? 0n) * (l.credit ? -1n : 1n)));
  const m = useFinancialMutation(() => api.reconcile({
    version: prior?.row.version ?? 0, reason: reason.trim(), account, day, revision: revision.trim(),
    lines: parsed.map((l) => ({ source_id: l.source.trim(), nano: l.nano!, credit: l.credit })),
    complete, exclusive, gross_without_discounts: gross, epsilon_nano: 0n, resolve_zero: false, coverage_attestation: "",
  }), ["settings", "audit", "ledger", "entries", "alerts", "overview"]);
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="Import billing evidence" description="One provider account and day. Amounts are exact USD from the provider's billing export; the server computes the comparison." width="max-w-2xl">
      <div className="space-y-4">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <Field label="Billing account" htmlFor="im-a"><select id="im-a" value={account} onChange={(e) => setAccount(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm">{accounts.map((a) => <option key={a.target} value={a.target}>{String(a.configuration.provider)} · {String(a.configuration.external_id)}</option>)}</select></Field>
          <Field label="Billing day" htmlFor="im-d"><Input id="im-d" type="date" value={day} onChange={(e) => setDay(e.target.value)} /></Field>
          <Field label="Export revision" htmlFor="im-r" hint="Identifies this export version"><Input id="im-r" value={revision} onChange={(e) => setRevision(e.target.value)} placeholder="2026-12-20T06:00Z" /></Field>
        </div>
        {prior ? <p className="rounded border border-info/30 bg-info-soft px-2 py-1.5 text-xs text-info">This day was already reconciled (v{prior.row.version}). Importing records a new revision; the server posts only the change in adjustment.</p> : null}
        <div>
          <div className="mb-1 flex items-center justify-between"><span className="text-xs font-[550] text-fg-2">Line items</span><Button size="xs" variant="ghost" icon={<Plus className="size-3" />} onClick={() => setLines((l) => [...l, { id: crypto.randomUUID(), source: "", amount: "", credit: false }])}>Add line</Button></div>
          <div className="space-y-1.5">
            {lines.map((l, i) => (
              <div key={l.id} className="grid grid-cols-[1fr_9rem_auto_auto] items-center gap-2">
                <Input aria-label={`Line ${i + 1} source id`} placeholder="Source line id" value={l.source} onChange={(e) => setLines((ls) => ls.map((x) => (x.id === l.id ? { ...x, source: e.target.value } : x)))} />
                <Input aria-label={`Line ${i + 1} amount (USD)`} inputMode="decimal" leading={<span className="text-fg-3">$</span>} invalid={!!l.amount && parseUsdInput(l.amount) === null} value={l.amount} onChange={(e) => setLines((ls) => ls.map((x) => (x.id === l.id ? { ...x, amount: e.target.value } : x)))} />
                <label className="flex items-center gap-1 text-xs text-fg-2"><input type="checkbox" className="accent-[var(--accent)]" checked={l.credit} onChange={(e) => setLines((ls) => ls.map((x) => (x.id === l.id ? { ...x, credit: e.target.checked } : x)))} />credit</label>
                <button type="button" aria-label={`Remove line ${i + 1}`} disabled={lines.length === 1} onClick={() => setLines((ls) => ls.filter((x) => x.id !== l.id))} className="rounded p-1 text-fg-3 hover:bg-bg-3 disabled:opacity-30"><Trash2 className="size-3.5" /></button>
              </div>
            ))}
          </div>
          <div className="mt-1.5 text-end text-xs text-fg-3">Net billed <Money nano={total} className="font-[560] text-fg-1" /></div>
        </div>
        <fieldset className="grid gap-1.5 text-xs text-fg-2">
          <legend className="sr-only">Evidence attestations</legend>
          <label className="flex gap-2"><input type="checkbox" className="accent-[var(--accent)]" checked={complete} onChange={(e) => setComplete(e.target.checked)} /><span><b className="font-[560] text-fg-1">Complete</b>: these lines are the provider's entire bill for this account and day.</span></label>
          <label className="flex gap-2"><input type="checkbox" className="accent-[var(--accent)]" checked={exclusive} onChange={(e) => setExclusive(e.target.checked)} /><span><b className="font-[560] text-fg-1">Exclusive</b>: the account is used only by traffic metered by this UsageGate organization.</span></label>
          <label className="flex gap-2"><input type="checkbox" className="accent-[var(--accent)]" checked={gross} onChange={(e) => setGross(e.target.checked)} /><span>Amounts are gross, before discounts.</span></label>
          {!complete || !exclusive ? <p className="text-warn">Without both attestations the server records the evidence as incomplete and posts no adjustment.</p> : null}
        </fieldset>
        <Field label="Reason" htmlFor="im-reason"><Input id="im-reason" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Monthly close: December day 20" /></Field>
        {error ? <p role="alert" className="text-xs text-danger">{error}</p> : null}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={!valid} loading={m.isPending} onClick={() => { setError(null); m.mutate(undefined, { onSuccess: (res) => { toast.success("Billing evidence recorded", { description: `Outcome: ${String((res as Record<string, unknown>).outcome ?? "recorded")}` }); onClose(); }, onError: (e) => setError(describeError(e)) }); }}>Reconcile</Button>
        </div>
      </div>
    </Modal>
  );
}

function AccountDialog({ row, onClose }: { row: AuditRow | null; onClose: () => void }) {
  const api = useApi();
  const c = row?.configuration ?? {};
  const [provider, setProvider] = useState(String(c.provider ?? "openai"));
  const [external, setExternal] = useState(String(c.external_id ?? ""));
  const [tz, setTz] = useState(String(c.timezone ?? "UTC"));
  const [delay, setDelay] = useState(Number(c.delay_hours ?? 24));
  const [reason, setReason] = useState("");
  const [error, setError] = useState<string | null>(null);
  const target = row?.target ?? crypto.randomUUID();
  const m = useFinancialMutation(() => api.setAccount(target, { version: row?.version ?? 0, reason: reason.trim(), provider, external_id: external.trim(), timezone: tz.trim(), delay_hours: delay }), ["settings", "audit"]);
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={row ? "Edit billing account" : "Add billing account"} description="Evidence for a day is treated as final only after the delay has passed in the account's timezone.">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="Provider" htmlFor="ac-p"><select id="ac-p" value={provider} onChange={(e) => setProvider(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm"><option value="openai">OpenAI</option><option value="anthropic">Anthropic</option><option value="google">Google Gemini</option></select></Field>
        <Field label="Provider account / project id" htmlFor="ac-e"><Input id="ac-e" value={external} onChange={(e) => setExternal(e.target.value)} /></Field>
        <Field label="Billing timezone" htmlFor="ac-t"><Input id="ac-t" value={tz} onChange={(e) => setTz(e.target.value)} /></Field>
        <Field label="Finality delay (hours)" htmlFor="ac-d"><Input id="ac-d" type="number" min={0} max={720} value={delay} onChange={(e) => setDelay(Number(e.target.value))} /></Field>
        <Field label="Reason" htmlFor="ac-r" className="sm:col-span-2"><Input id="ac-r" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
        {row ? <div className="text-[11px] text-fg-3 sm:col-span-2">Account <IdChip id={row.target} /> · last changed {fmtFull(row.changed_at)}</div> : null}
        {error ? <p role="alert" className="text-xs text-danger sm:col-span-2">{error}</p> : null}
        <div className="flex justify-end gap-2 sm:col-span-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" disabled={!external.trim() || reason.trim().length < 3} loading={m.isPending} onClick={() => m.mutate(undefined, { onSuccess: () => { toast.success("Billing account saved"); onClose(); }, onError: (e) => setError(describeError(e)) })}>Save</Button></div>
      </div>
    </Modal>
  );
}
