import { PlanFailureFields, PolicyBadge, planFailureDraft, planFailureInput } from "../budgets/FailurePolicy";
import { useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { Building2, Pencil, Plus, Search, Upload, Users } from "lucide-react";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { describeError, UnsupportedError } from "@/api/errors";
import { useOrg, useRecords } from "@/api/queries";
import type { CustomerDetail, CustomerRow, CustomerUsage, CustomerUsagePoint, PlanRow } from "@/api/types";
import { useSession } from "@/auth/session";
import { Meter, Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Modal } from "@/design/overlay";
import { Button, Field, Input, Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState, UnsupportedState } from "@/design/states";
import { cn } from "@/lib/cn";
import { formatTenthsPercent, nanoOrZero, parseUsdInput, shareTenths, toUsdInput } from "@/lib/money";
import { fmtDate, fmtFull, relative } from "@/lib/time";
import { useUi } from "@/state/ui";
import { isOpenWindow } from "../shared/budget";
import { ReasonDialog } from "../shared/ReasonDialog";
import { useBudgetNodes } from "../shared/filters";

const WINDOWS = ["day", "week", "month"] as const;
type WindowKind = (typeof WINDOWS)[number];
type Overrides = Partial<Record<WindowKind, bigint>>;

function parseOverrides(text: Record<WindowKind, string>): Overrides | string {
  const out: Overrides = {};
  for (const k of WINDOWS) {
    const raw = text[k].trim();
    if (!raw) continue;
    const value = parseUsdInput(raw);
    if (value === null) return `Enter a valid USD amount for ${k} (or leave blank).`;
    out[k] = value;
  }
  return out;
}

export function CustomerRegistry() {
  const api = useApi();
  const org = useOrg();
  const { isAdmin } = useSession();
  const client = useQueryClient();
  const [params, setParams] = useSearchParams();
  const range = useUi((s) => s.range);
  const planQ = useRecords("plans", { limit: 200 });
  const customerQ = useRecords("customers", { limit: 500 });
  const { byId: budgetById } = useBudgetNodes();
  const [search, setSearch] = useState("");
  const [planModal, setPlanModal] = useState<PlanRow | null | false>(false);
  const [customerModal, setCustomerModal] = useState<CustomerRow | null | false>(false);
  const [bulkOpen, setBulkOpen] = useState(false);
  const [suspend, setSuspend] = useState<CustomerRow | null>(null);
  const plans = useMemo(() => ((planQ.data?.items ?? []) as PlanRow[]).filter((p) => !p.valid_to), [planQ.data]);
  const planById = useMemo(() => new Map(plans.map((p) => [p.plan_id, p])), [plans]);
  const allCustomers = useMemo(() => [...((customerQ.data?.items ?? []) as CustomerRow[])].sort((a, b) => a.external_id.localeCompare(b.external_id)), [customerQ.data]);
  const customers = allCustomers.filter((c) => !search.trim() || `${c.external_id} ${c.status} ${planById.get(c.plan_id)?.name ?? ""}`.toLowerCase().includes(search.trim().toLowerCase()));
  const selectedExternal = params.get("customer") ?? customers[0]?.external_id ?? null;
  const selected = allCustomers.find((c) => c.external_id === selectedExternal);
  const detail = useQuery({
    queryKey: [org, "customer-detail", selectedExternal],
    queryFn: () => api.customerDetail(selectedExternal!),
    enabled: Boolean(selectedExternal),
  });
  const usage = useQuery({
    queryKey: [org, "customer-usage", selectedExternal, range.start, range.end],
    queryFn: () => api.customerUsage(selectedExternal!, { start: range.start, end: range.end }),
    enabled: Boolean(selectedExternal),
  });
  const select = (externalId: string) => setParams((p) => { const n = new URLSearchParams(p); n.set("view", "registry"); n.set("customer", externalId); return n; }, { replace: true });
  const refresh = () => {
    void client.invalidateQueries({ predicate: (q) => q.queryKey[0] === org && (q.queryKey[1] === "records" || String(q.queryKey[1]).startsWith("customer-")) });
  };
  const suspendMutation = async (reason: string) => {
    if (!suspend) return;
    await api.saveCustomer(suspend.external_id, {
      version: suspend.version,
      reason,
      plan: suspend.plan_id,
      timezone: suspend.timezone,
      overrides: Object.fromEntries(WINDOWS.filter((k) => suspend.overrides[k] !== undefined).map((k) => [k, BigInt(suspend.overrides[k]!)])),
      suspended: suspend.status !== "suspended",
    });
    refresh();
    toast.success(suspend.status === "suspended" ? "Customer reactivated" : "Customer suspended");
  };
  const unsupported = planQ.error instanceof UnsupportedError ? planQ.error : null;

  return (
    <Page wide>
      <PageHeader
        title="Customers"
        description="Stable customer identities, subscription plan templates and automatic per-customer budgets. Limits are enforced atomically with shared organization and project caps."
        actions={
          <>
            <Button asChild size="sm" variant="ghost"><Link to="/customers">Spend view</Link></Button>
            {isAdmin ? (
              <>
                <Button size="sm" variant="outline" icon={<Plus className="size-3.5" />} onClick={() => setPlanModal(null)}>New plan</Button>
                <Button size="sm" variant="outline" icon={<Upload className="size-3.5" />} onClick={() => setBulkOpen(true)}>Bulk import</Button>
                <Button size="sm" variant="primary" icon={<Plus className="size-3.5" />} onClick={() => setCustomerModal(null)}>Add customer</Button>
              </>
            ) : null}
          </>
        }
      />
      {unsupported ? (
        <UnsupportedState gap={unsupported.gap} title="Customer plans need a newer server">{unsupported.message}</UnsupportedState>
      ) : (
        <>
          <Panel title="Plan templates" description="One template drives every customer assigned to it. Plan changes update existing counters in place and preserve consumption.">
            {planQ.isError ? <ErrorState error={planQ.error} retry={() => void planQ.refetch()} compact /> : planQ.isPending ? (
              <div className="grid grid-cols-1 gap-3 p-4 sm:grid-cols-2 xl:grid-cols-3">{[0, 1, 2].map((i) => <Skeleton key={i} className="h-28" />)}</div>
            ) : plans.length === 0 ? (
              <EmptyState compact title="No plan templates" action={isAdmin ? <Button size="sm" variant="primary" onClick={() => setPlanModal(null)}>Create the first plan</Button> : null}>
                Define daily, weekly or monthly limits once, then assign customers to the plan without configuring each customer by hand.
              </EmptyState>
            ) : (
              <ul className="grid grid-cols-1 gap-3 bg-bg-1 p-4 sm:grid-cols-2 xl:grid-cols-3">
                {plans.map((p) => (
                  <li key={p.plan_id} className="rounded-lg border border-line bg-bg-1 p-4">
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <div className="flex items-center gap-2 text-sm font-[600] text-fg-1">{p.name}<Badge>v{p.version}</Badge>{p.strict ? <Badge tone="warn">strict</Badge> : null}{p.failure && p.failure.policy !== "fail_closed" ? <PolicyBadge policy={p.failure.policy} /> : null}</div>
                        <div className="mt-0.5 text-[11px] text-fg-3">{p.timezone} · {allCustomers.filter((c) => c.plan_id === p.plan_id).length} customer(s)</div>
                      </div>
                      {isAdmin ? <Button size="xs" variant="ghost" icon={<Pencil className="size-3" />} onClick={() => setPlanModal(p)}>Edit</Button> : null}
                    </div>
                    <dl className="mt-3 grid grid-cols-3 gap-2 text-xs">
                      {WINDOWS.map((k) => (
                        <div key={k} className="rounded-md border border-line bg-bg-2 px-2 py-1.5">
                          <dt className="text-[10px] uppercase tracking-wider text-fg-3">{k}</dt>
                          <dd className="mt-0.5 font-mono text-[12px] text-fg-1">{p[`${k}_limit_nano`] ? <Money nano={nanoOrZero(p[`${k}_limit_nano`]!)} digits={0} /> : "—"}</dd>
                        </div>
                      ))}
                    </dl>
                    {p.parent_id ? <div className="mt-2 text-[11px] text-fg-4">Shared parent · <span className="text-fg-3">{budgetById.get(p.parent_id)?.name ?? p.parent_id.slice(0, 8)}</span></div> : null}
                  </li>
                ))}
              </ul>
            )}
          </Panel>

          <div className="mt-4 grid grid-cols-1 gap-4 items-start xl:grid-cols-[minmax(0,420px)_minmax(0,1fr)]">
            <Panel
              title={`${allCustomers.length} customers`}
              description="Searchable external identifiers. Suspended customers are denied without discarding consumption."
              actions={<Input aria-label="Search customers" className="h-7 w-44" leading={<Search className="size-3.5" />} value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search customer" />}
            >
              {customerQ.isError ? <ErrorState error={customerQ.error} retry={() => void customerQ.refetch()} /> : customerQ.isPending ? (
                <div className="space-y-2 p-4">{[0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className="h-10" />)}</div>
              ) : customers.length === 0 ? (
                <EmptyState compact title="No customers" action={isAdmin ? <Button size="sm" variant="primary" onClick={() => setCustomerModal(null)}>Add customer</Button> : null}>Import customers in bulk or add one identity to materialize budgets on first use.</EmptyState>
              ) : (
                <ul className="max-h-[640px] divide-y divide-line/60 overflow-y-auto">
                  {customers.map((c) => {
                    const active = c.external_id === selectedExternal;
                    const plan = planById.get(c.plan_id);
                    return (
                      <li key={c.external_id}>
                        <button type="button" onClick={() => select(c.external_id)} className={cn("flex w-full items-center gap-3 px-4 py-2.5 text-start hover:bg-bg-2", active && "bg-accent-soft/40")}>
                          <span className="flex size-7 shrink-0 items-center justify-center rounded-md border border-line bg-bg-2 text-[10px] font-[650] text-fg-2">{c.external_id.slice(0, 2).toUpperCase()}</span>
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-[13px] font-[540] text-fg-1">{c.external_id}</span>
                            <span className="block truncate text-[11px] text-fg-3">{plan?.name ?? "Unknown plan"} · v{c.version}{Object.keys(c.overrides).length ? " · override" : ""}</span>
                          </span>
                          <Badge tone={c.status === "suspended" ? "warn" : "ok"}>{c.status}</Badge>
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
            </Panel>

            {selectedExternal ? (
              <CustomerDetailPanel
                externalId={selectedExternal}
                customer={selected}
                plan={selected ? planById.get(selected.plan_id) : undefined}
                detail={detail}
                usage={usage}
                isLoading={planQ.isPending || customerQ.isPending}
                isAdmin={isAdmin}
                onEdit={() => selected && setCustomerModal(selected)}
                onSuspend={() => selected && setSuspend(selected)}
              />
            ) : <Panel><EmptyState title="Select a customer" icon={<Users />}>Customer plans, nodes, counters and usage history appear here.</EmptyState></Panel>}
          </div>
        </>
      )}
      {planModal !== false ? <PlanDialog plan={planModal} plans={plans} onClose={() => setPlanModal(false)} onSaved={refresh} /> : null}
      {customerModal !== false ? <CustomerDialog customer={customerModal} plans={plans} onClose={() => setCustomerModal(false)} onSaved={refresh} /> : null}
      {bulkOpen ? <BulkDialog plans={plans} onClose={() => setBulkOpen(false)} onSaved={refresh} /> : null}
      {suspend ? (
        <ReasonDialog
          title={suspend.status === "suspended" ? `Reactivate ${suspend.external_id}` : `Suspend ${suspend.external_id}`}
          description={suspend.status === "suspended" ? "New admissions are allowed again under the customer's current plan. Consumption is unchanged." : "New admissions for this customer are denied. Existing holds, counters and history are preserved."}
          confirmLabel={suspend.status === "suspended" ? "Reactivate" : "Suspend"}
          danger={suspend.status !== "suspended"}
          onConfirm={suspendMutation}
          onClose={() => setSuspend(null)}
        />
      ) : null}
    </Page>
  );
}

function CustomerDetailPanel({
  externalId, customer, plan, detail, usage, isLoading, isAdmin, onEdit, onSuspend,
}: {
  externalId: string;
  customer?: CustomerRow;
  plan?: PlanRow;
  detail: UseQueryResult<CustomerDetail>;
  usage: UseQueryResult<CustomerUsage>;
  isLoading: boolean;
  isAdmin: boolean;
  onEdit: () => void;
  onSuspend: () => void;
}) {
  const askAgent = useUi((s) => s.askAgent);
  if (detail.isError) return <Panel><ErrorState error={detail.error} retry={() => void detail.refetch()} /></Panel>;
  if (detail.isPending || isLoading || !detail.data) return <Panel><div className="space-y-3 p-4"><Skeleton className="h-10 w-48" /><Skeleton className="h-28" /><Skeleton className="h-40" /></div></Panel>;
  const d = detail.data;
  const rows = usage.data?.points ?? [];
  return (
    <div className="space-y-4">
      <Panel
        title={<span className="flex items-center gap-2"><Building2 className="size-4 text-fg-3" />{externalId}<Badge tone={d.customer.status === "suspended" ? "warn" : "ok"}>{d.customer.status}</Badge></span>}
        description={<>Customer identity <span className="font-mono">{d.customer.customer_id.slice(0, 8)}</span> · version {d.customer.version}</>}
        actions={
          <>
            <Button size="xs" variant="ghost" onClick={() => askAgent(`Why is ${externalId}'s spending changing, and how close is their budget?`, [{ id: `customer-${externalId}`, kind: "customer", label: `customer: ${externalId}`, filter: { tag: "customer", value: externalId } }])}>Ask agent</Button>
            {isAdmin ? <Button size="xs" variant="outline" icon={<Pencil className="size-3" />} onClick={onEdit}>Edit</Button> : null}
            {isAdmin ? <Button size="xs" variant={d.customer.status === "suspended" ? "secondary" : "ghost"} onClick={onSuspend}>{d.customer.status === "suspended" ? "Reactivate" : "Suspend"}</Button> : null}
          </>
        }
      >
        <div className="grid grid-cols-2 gap-px bg-line sm:grid-cols-4">
          {[
            ["Plan", d.plan ? `${d.plan.name} v${d.plan.version}` : "—"],
            ["Timezone", d.customer.timezone ?? d.plan?.timezone ?? "UTC"],
            ["Overrides", Object.keys(d.customer.overrides).length ? WINDOWS.filter((k) => d.customer.overrides[k] !== undefined).map((k) => `${k}: ${toUsdInput(BigInt(d.customer.overrides[k]!))}`).join(", ") : "plan defaults"],
            ["External ID", <span className="font-mono text-xs">{d.customer.external_id}</span>],
          ].map(([label, value]) => (
            <div key={String(label)} className="min-w-0 bg-bg-1 px-3 py-2.5">
              <div className="text-[11px] text-fg-3">{label}</div>
              <div className="mt-0.5 truncate text-[13px] text-fg-1">{value}</div>
            </div>
          ))}
        </div>
      </Panel>

      <Panel title="Materialized customer budgets" description="Nodes created on first use from the subscribed plan; limit changes stay on the same counters">
        {d.nodes.length === 0 ? <EmptyState compact title="No nodes materialized yet">The first admitted request for this customer creates one budget node per configured window.</EmptyState> : (
          <ul className="divide-y divide-line/60">
            {d.nodes.map((n) => {
              const counter = n.counters?.find((c) => isOpenWindow(c, Date.now()));
              const limit = nanoOrZero(n.limit_nano);
              const spent = nanoOrZero(counter?.spent_nano);
              const held = nanoOrZero(counter?.held_nano);
              const uncertain = nanoOrZero(counter?.uncertain_nano);
              const provisional = nanoOrZero(counter?.provisional_nano);
              const used = spent + held + uncertain;
              return (
                <li key={n.node_id} className="px-4 py-3">
                  <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className="flex items-center gap-2 font-[550] capitalize text-fg-1">{n.window_kind}<Badge>{n.node_window ?? n.window_kind}</Badge>{n.strict ? <Badge tone="warn">strict</Badge> : null}{n.suspended ? <Badge tone="warn">applies suspended</Badge> : null}</span>
                    <span className="flex items-center gap-2 text-fg-3"><Money nano={used} /> of <Money nano={limit} digits={0} /><span className="num">{formatTenthsPercent(shareTenths(used, limit), false)}</span></span>
                  </div>
                  <Meter limit={limit} spent={spent} held={held} uncertain={uncertain} provisional={provisional} />
                  <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-0.5 text-[11px] text-fg-3">
                    <span>Node <span className="font-mono">{n.node_id.slice(0, 8)}</span></span>
                    <span>Confirmed <Money nano={spent - provisional} /></span>
                    {provisional > 0n ? <span>Provisional <Money nano={provisional} /></span> : null}
                    <span>Held <Money nano={held} /></span>
                    <span>Uncertain <Money nano={uncertain} /></span>
                    {counter?.window_end ? <span>Resets {fmtDate(counter.window_end)}</span> : null}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </Panel>

      <div className="grid grid-cols-1 gap-4">
        <Panel title="Usage history" description={<>Confirmed spending by UTC day, provider and model · {fmtDate(usage.data?.points[0]?.bucket_day ?? new Date().toISOString())} back</>}>
          {usage.isError ? <ErrorState error={usage.error} compact /> : usage.isPending ? <Skeleton className="m-4 h-32" /> : rows.length === 0 ? <EmptyState compact title="No admitted usage in this range" /> : (
            <div className="max-h-72 overflow-auto">
              <table className="w-full text-xs">
                <thead className="sticky top-0 bg-bg-1"><tr className="border-b border-line text-fg-3"><th className="px-4 py-1.5 text-start font-[550]">Day</th><th className="px-3 py-1.5 text-start font-[550]">Provider · model</th><th className="px-3 py-1.5 text-end font-[550]">Requests</th><th className="px-3 py-1.5 text-end font-[550]">Confirmed</th><th className="px-4 py-1.5 text-end font-[550]">Exposure</th></tr></thead>
                <tbody>
                  {rows.slice(0, 40).map((p: CustomerUsagePoint) => (
                    <tr key={`${p.bucket_day}-${p.provider}-${p.model}`} className="border-b border-line/60">
                      <td className="num px-4 py-1.5 text-fg-2">{p.bucket_day}</td>
                      <td className="px-3 py-1.5"><span className="text-fg-3">{p.provider}</span> <span className="font-mono text-[11.5px]">{p.model}</span></td>
                      <td className="num px-3 py-1.5 text-end">{p.requests}</td>
                      <td className="px-3 py-1.5 text-end"><Money nano={nanoOrZero(p.confirmed_nano)} /></td>
                      <td className="px-4 py-1.5 text-end"><Money nano={nanoOrZero(p.uncertain_nano) + nanoOrZero(p.provisional_nano)} className="text-fg-3" /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Panel>
        <Panel title="Configuration history" description="Plan, override and suspension changes">
          {d.history.length === 0 ? <EmptyState compact title="No recorded changes" /> : (
            <ol className="max-h-72 divide-y divide-line/60 overflow-y-auto">
              {d.history.slice(0, 20).map((h) => (
                <li key={`${h.version}-${h.changed_at}`} className="px-4 py-2 text-xs">
                  <div className="flex items-start justify-between gap-2">
                    <span className="text-fg-1">{h.reason}</span>
                    <span className="shrink-0 text-fg-3" title={fmtFull(h.changed_at)}>{relative(h.changed_at)}</span>
                  </div>
                  <div className="text-fg-3">v{h.version} · {h.actor}</div>
                </li>
              ))}
            </ol>
          )}
        </Panel>
      </div>
      {customer && plan ? <span className="sr-only">{plan.name} {customer.external_id}</span> : null}
    </div>
  );
}

function PlanDialog({ plan, plans, onClose, onSaved }: { plan: PlanRow | null; plans: PlanRow[]; onClose: () => void; onSaved: () => void }) {
  const api = useApi();
  const { nodes } = useBudgetNodes();
  const [name, setName] = useState(plan?.name ?? "");
  const [timezone, setTimezone] = useState(plan?.timezone ?? "UTC");
  const [limits, setLimits] = useState<Record<WindowKind, string>>({
    day: plan?.day_limit_nano ? toUsdInput(BigInt(plan.day_limit_nano)) : "",
    week: plan?.week_limit_nano ? toUsdInput(BigInt(plan.week_limit_nano)) : "",
    month: plan?.month_limit_nano ? toUsdInput(BigInt(plan.month_limit_nano)) : "",
  });
  const [strict, setStrict] = useState(plan?.strict ?? false);
  const [parent, setParent] = useState(plan?.parent_id ?? "");
  const [failure, setFailure] = useState(() => planFailureDraft(plan?.failure));
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const failureInput = planFailureInput(failure, strict);
  const parsed = parseOverrides(limits);
  const configured = typeof parsed === "object" ? WINDOWS.filter((k) => parsed[k] !== undefined) : [];
  const valid = name.trim().length > 0 && timezone.trim().length > 0 && configured.length > 0 && reason.trim().length >= 3 && failureInput.problem === null;
  const save = async () => {
    if (typeof parsed === "string") { setError(parsed); return; }
    setBusy(true); setError(null);
    try {
      await api.savePlan(plan?.plan_id ?? crypto.randomUUID(), {
        version: plan?.version ?? 0, reason: reason.trim(), name: name.trim(), timezone: timezone.trim(),
        day_limit_nano: parsed.day ?? null, week_limit_nano: parsed.week ?? null, month_limit_nano: parsed.month ?? null,
        strict, parent: parent || null, failure: failureInput.rule,
      });
      toast.success(plan ? `Plan ${name.trim()} updated` : `Plan ${name.trim()} created`);
      onSaved();
      onClose();
    } catch (e) {
      setError(e instanceof UnsupportedError ? e.message : describeError(e));
    } finally { setBusy(false); }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={plan ? `Edit plan · ${plan.name}` : "New subscription plan"} description="Limits apply per customer window. Existing customer counters are updated in place and keep their consumption." width="max-w-xl">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="Plan name" htmlFor="ps-name"><Input id="ps-name" value={name} onChange={(e) => setName(e.target.value)} /></Field>
        <Field label="Timezone (IANA)" htmlFor="ps-tz"><Input id="ps-tz" value={timezone} onChange={(e) => setTimezone(e.target.value)} /></Field>
        {WINDOWS.map((k) => (
          <Field key={k} label={`${k[0]!.toUpperCase()}${k.slice(1)} limit (USD, optional)`} htmlFor={`pl-${k}`}>
            <Input id={`pl-${k}`} inputMode="decimal" leading={<span className="text-fg-3">$</span>} placeholder="Disabled" value={limits[k]} onChange={(e) => setLimits((l) => ({ ...l, [k]: e.target.value }))} />
          </Field>
        ))}
        <Field label="Shared parent budget (optional)" htmlFor="ps-parent" className="sm:col-span-2">
          <select id="ps-parent" value={parent} onChange={(e) => setParent(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm">
            <option value="">Top level (organization root still applies when matched)</option>
            {nodes.map((n) => <option key={n.node_id} value={n.node_id}>{n.name}</option>)}
          </select>
        </Field>
        <label className="flex items-start gap-2 text-xs text-fg-2 sm:col-span-2">
          <input type="checkbox" className="mt-0.5 accent-[var(--accent)]" checked={strict} onChange={(e) => setStrict(e.target.checked)} />
          <span><b className="font-[560] text-fg-1">Strict enforcement</b>: only requests with verified bounds are admitted for customers on this plan.</span>
        </label>
        <PlanFailureFields draft={failure} onChange={setFailure} strict={strict} />
        {failureInput.problem && failure.policy !== "fail_closed" ? <p role="alert" className="text-xs text-danger sm:col-span-2">{failureInput.problem}</p> : null}
        <Field label="Reason (audit log)" htmlFor="ps-reason" className="sm:col-span-2"><Input id="ps-reason" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="e.g. Monthly plan review" /></Field>
        {plans.length === 0 && !plan ? <p className="text-[11px] text-fg-4 sm:col-span-2">At least one window limit is required. Customers added before the first plan is created stay unavailable until assigned.</p> : null}
        {error ? <p role="alert" className="text-xs text-danger sm:col-span-2">{error}</p> : null}
        <div className="flex justify-end gap-2 sm:col-span-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" disabled={!valid} loading={busy} onClick={() => void save()}>{plan ? "Save plan" : "Create plan"}</Button></div>
      </div>
    </Modal>
  );
}

function CustomerDialog({ customer, plans, onClose, onSaved }: { customer: CustomerRow | null; plans: PlanRow[]; onClose: () => void; onSaved: () => void }) {
  const api = useApi();
  const [externalId, setExternalId] = useState(customer?.external_id ?? "");
  const [planId, setPlanId] = useState(customer?.plan_id ?? plans[0]?.plan_id ?? "");
  const [timezone, setTimezone] = useState(customer?.timezone ?? "");
  const [overrides, setOverrides] = useState<Record<WindowKind, string>>({
    day: customer?.overrides.day !== undefined ? toUsdInput(BigInt(customer.overrides.day)) : "",
    week: customer?.overrides.week !== undefined ? toUsdInput(BigInt(customer.overrides.week)) : "",
    month: customer?.overrides.month !== undefined ? toUsdInput(BigInt(customer.overrides.month)) : "",
  });
  const [suspended, setSuspended] = useState(customer?.status === "suspended");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const parsed = parseOverrides(overrides);
  const valid = externalId.trim().length > 0 && externalId.trim().length <= 128 && planId.length > 0 && reason.trim().length >= 3 && typeof parsed === "object";
  const save = async () => {
    if (typeof parsed === "string") { setError(parsed); return; }
    setBusy(true); setError(null);
    try {
      await api.saveCustomer(externalId.trim(), {
        version: customer?.version ?? 0, reason: reason.trim(), plan: planId, timezone: timezone.trim() || null,
        overrides: parsed, suspended,
      });
      toast.success(customer ? `Customer ${externalId.trim()} updated` : `Customer ${externalId.trim()} added`);
      onSaved();
      onClose();
    } catch (e) {
      setError(e instanceof UnsupportedError ? e.message : describeError(e));
    } finally { setBusy(false); }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={customer ? `Edit customer · ${customer.external_id}` : "Add customer"} description="The external identifier is stable and should match the trusted customer context on admissions." width="max-w-xl">
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="External customer identifier" htmlFor="cu-ext"><Input id="cu-ext" value={externalId} disabled={Boolean(customer)} onChange={(e) => setExternalId(e.target.value)} maxLength={128} placeholder="e.g. acme-edu" /></Field>
        <Field label="Subscription plan" htmlFor="cu-plan"><select id="cu-plan" value={planId} onChange={(e) => setPlanId(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm">{plans.map((p) => <option key={p.plan_id} value={p.plan_id}>{p.name} v{p.version}</option>)}</select></Field>
        <Field label="Timezone override (optional)" htmlFor="cu-tz" hint="Blank inherits the plan timezone"><Input id="cu-tz" value={timezone} onChange={(e) => setTimezone(e.target.value)} placeholder="Inherit" /></Field>
        <div className="hidden sm:block" />
        {WINDOWS.map((k) => (
          <Field key={k} label={`${k[0]!.toUpperCase()}${k.slice(1)} override (USD)`} htmlFor={`cu-${k}`}>
            <Input id={`cu-${k}`} inputMode="decimal" leading={<span className="text-fg-3">$</span>} placeholder="Use plan limit" value={overrides[k]} onChange={(e) => setOverrides((o) => ({ ...o, [k]: e.target.value }))} />
          </Field>
        ))}
        <label className="flex items-center gap-2 text-xs text-fg-2 sm:col-span-2">
          <input type="checkbox" className="accent-[var(--accent)]" checked={suspended} onChange={(e) => setSuspended(e.target.checked)} />
          Suspended: deny new admissions for this customer. Existing commitments and history stay intact.
        </label>
        <Field label="Reason (audit log)" htmlFor="cu-reason" className="sm:col-span-2"><Input id="cu-reason" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
        {customer ? <p className="text-[11px] text-fg-4 sm:col-span-2">Editing plan or overrides updates materialized node limits in place, preserving consumed counters.</p> : <p className="text-[11px] text-fg-4 sm:col-span-2">No budget node is created manually: the first admitted request materializes the plan windows for this identity.</p>}
        {error ? <p role="alert" className="text-xs text-danger sm:col-span-2">{error}</p> : null}
        <div className="flex justify-end gap-2 sm:col-span-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" disabled={!valid} loading={busy} onClick={() => void save()}>{customer ? "Save customer" : "Add customer"}</Button></div>
      </div>
    </Modal>
  );
}

function BulkDialog({ plans, onClose, onSaved }: { plans: PlanRow[]; onClose: () => void; onSaved: () => void }) {
  const api = useApi();
  const [text, setText] = useState("");
  const [planId, setPlanId] = useState(plans[0]?.plan_id ?? "");
  const [timezone, setTimezone] = useState("UTC");
  const [suspended, setSuspended] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ids = useMemo(() => [...new Set(text.split(/[\n,]/).map((x) => x.trim()).filter(Boolean))], [text]);
  const invalid = ids.some((x) => x.length > 128);
  const valid = ids.length > 0 && ids.length <= 100_000 && !invalid && planId && reason.trim().length >= 3;
  const save = async () => {
    setBusy(true); setError(null);
    try {
      const result = await api.bulkCustomers({ version: 0, reason: reason.trim(), plan: planId, timezone: timezone.trim() || null, suspended, external_ids: ids, items: [] });
      toast.success(`Imported ${result.created} customer identities`, { description: `${result.total} valid external IDs · no manual budget nodes created` });
      onSaved();
      onClose();
    } catch (e) {
      setError(e instanceof UnsupportedError ? e.message : describeError(e));
    } finally { setBusy(false); }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="Bulk import customers" description="One request creates thousands of identities without per-customer configuration. Budget nodes materialize lazily on first admission." width="max-w-xl">
      <div className="space-y-3">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <Field label="Default plan" htmlFor="bi-plan"><select id="bi-plan" value={planId} onChange={(e) => setPlanId(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm">{plans.map((p) => <option key={p.plan_id} value={p.plan_id}>{p.name} v{p.version}</option>)}</select></Field>
          <Field label="Timezone (optional)" htmlFor="bi-tz"><Input id="bi-tz" value={timezone} onChange={(e) => setTimezone(e.target.value)} placeholder="Inherit plan" /></Field>
        </div>
        <Field label="External customer identifiers" htmlFor="bi-ids" hint={`${ids.length.toLocaleString("en-US")} unique identifier(s) · one per line or comma-separated · max 100,000`}>
          <textarea id="bi-ids" value={text} onChange={(e) => setText(e.target.value)} rows={8} className="w-full rounded-md border border-line bg-inset p-2 font-mono text-xs text-fg-1 outline-none hover:border-line-strong focus:border-accent-line focus:ring-2 focus:ring-accent/20" placeholder={"customer-001\ncustomer-002\ncustomer-003"} />
        </Field>
        {invalid ? <p className="text-xs text-danger">Identifiers must be at most 128 characters.</p> : null}
        <label className="flex items-center gap-2 text-xs text-fg-2"><input type="checkbox" className="accent-[var(--accent)]" checked={suspended} onChange={(e) => setSuspended(e.target.checked)} />Create identities suspended</label>
        <Field label="Reason (audit log)" htmlFor="bi-reason"><Input id="bi-reason" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
        {error ? <p role="alert" className="text-xs text-danger">{error}</p> : null}
        <div className="flex justify-end gap-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" disabled={!valid} loading={busy} onClick={() => void save()}>Import {ids.length.toLocaleString("en-US")} identities</Button></div>
      </div>
    </Modal>
  );
}
