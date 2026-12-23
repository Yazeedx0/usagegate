import { Check, Minus } from "lucide-react";
import { useMemo } from "react";
import { Link } from "react-router";
import { period, useCapabilities, useRecords, useSpending } from "@/api/queries";
import type { AuditRow, ProviderCapability } from "@/api/types";
import { Money } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Tip } from "@/design/overlay";
import { Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { cn } from "@/lib/cn";
import { providerName } from "@/lib/provider";
import { nanoOrZero } from "@/lib/money";
import { useUi } from "@/state/ui";
import { currentRules, parseCatalog } from "../pricing/catalog";

interface ProviderStatus { provider: string; discovered: number; priced: number; integrated: ProviderCapability[]; verified: boolean }

export function ProvidersPage() {
  const caps = useCapabilities();
  const settings = useRecords("settings", { q: "snapshot", limit: 50 });
  const range = useUi((s) => s.range);
  const spend = useSpending(period(range, { group: "provider", limit: 50 }));
  const models = useSpending(period(range, { group: "model", limit: 200 }));

  const statuses = useMemo(() => {
    const active = ((settings.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "active").map(parseCatalog);
    const known = new Map<string, Set<string>>();
    const priced = new Map<string, Set<string>>();
    for (const c of active) {
      for (const m of c.snapshot?.models ?? []) known.set(m.provider, (known.get(m.provider) ?? new Set()).add(m.model));
      for (const r of currentRules(c.snapshot)) priced.set(r.provider, (priced.get(r.provider) ?? new Set()).add(r.model));
    }
    const names = new Set<string>([...known.keys(), ...priced.keys(), ...(caps.data?.providers ?? []).map((p) => p.provider)]);
    return [...names].sort().map<ProviderStatus>((p) => {
      const integrated = (caps.data?.providers ?? []).filter((c) => c.provider === p);
      return { provider: p, discovered: known.get(p)?.size ?? 0, priced: priced.get(p)?.size ?? 0, integrated, verified: integrated.some((c) => c.verified_on) };
    });
  }, [settings.data, caps.data]);

  const loading = caps.isPending || settings.isPending;
  return (
    <Page wide>
      <PageHeader title="Providers & models" description="What UsageGate knows about each provider, kept distinct: discovered in a catalog, priced, integrated with an SDK adapter, and verified against the real SDK." />
      <Panel title="Support matrix" className="mb-4">
        {caps.isError ? <ErrorState error={caps.error} retry={() => void caps.refetch()} /> : loading ? <Skeleton className="m-4 h-32" /> : statuses.length === 0 ? <EmptyState title="No providers known" /> : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[720px] text-[13px]">
              <thead><tr className="border-b border-line text-xs text-fg-3">
                <th className="px-4 py-2 text-start font-[550]">Provider</th>
                {[["Discovered", "Models listed in an active price catalog"], ["Priced", "Models with an active price rule"], ["Integrated", "SDK adapter available for guarded calls"], ["Verified", "Adapter verified against a recorded SDK version"]].map(([h, t]) => (
                  <th key={h} className="px-3 py-2 text-start font-[550]"><Tip content={t}><span className="cursor-help border-b border-dotted border-fg-4">{h}</span></Tip></th>
                ))}
                <th className="px-4 py-2 text-end font-[550]">Spend (range)</th>
              </tr></thead>
              <tbody>
                {statuses.map((s) => (
                  <tr key={s.provider} className="border-b border-line/60">
                    <td className="px-4 py-2.5 font-[560]">{providerName(s.provider)}</td>
                    <td className="px-3 py-2.5"><Cell ok={s.discovered > 0}>{s.discovered} models</Cell></td>
                    <td className="px-3 py-2.5"><Cell ok={s.priced > 0}>{s.priced} models</Cell></td>
                    <td className="px-3 py-2.5"><Cell ok={s.integrated.length > 0}>{s.integrated.map((i) => i.api).join(", ") || "not integrated"}</Cell></td>
                    <td className="px-3 py-2.5"><Cell ok={s.verified}>{s.integrated.find((i) => i.verified_on)?.verified_on ?? "not verified"}</Cell></td>
                    <td className="px-4 py-2.5 text-end"><Money nano={nanoOrZero(spend.data?.points.find((p) => p.label === s.provider)?.confirmed_nano)} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2 2xl:grid-cols-3">
        {(caps.data?.providers ?? []).map((c) => (
          <Panel key={`${c.provider}-${c.api}`} title={<span className="flex items-center gap-2">{c.name ?? `${c.provider} · ${c.api}`}{c.strict_eligible ? <Badge tone="ok">strict eligible</Badge> : <Badge tone="warn" title="Requests cannot have a verified upper bound, so strict budgets deny them">not strict eligible</Badge>}</span>} description={<span className="font-mono">{c.provider} · {c.api}{c.sdk ? ` · ${c.sdk}` : ""}</span>}>
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 p-4 text-xs">
              {([["Usage", c.usage], ["Streaming", c.streaming], ["Pricing", c.pricing], ["Upper bound", c.upper_bound], ["Retries", c.retry], ["SDK integration", c.sdk_integration], ["Protocol", c.protocol], ["Evidence", c.evidence.join(", ")]] as [string, string][]).map(([k, v]) => (
                <div key={k} className="contents"><dt className="text-fg-3">{k}</dt><dd className="text-fg-1">{v || "—"}</dd></div>
              ))}
              <dt className="text-fg-3">Dimensions</dt>
              <dd className="flex flex-wrap gap-1">{c.dimensions.map((d) => <span key={d} className="rounded bg-bg-3 px-1.5 py-0.5 font-mono text-[10.5px]">{d}</span>)}</dd>
              {c.ignored_usage_counters.length ? (<><dt className="text-fg-3" title="Read from the provider response but not billed, because they are already part of another counter">Not billed twice</dt><dd className="flex flex-wrap gap-1">{c.ignored_usage_counters.map((d) => <span key={d} className="rounded bg-bg-3 px-1.5 py-0.5 font-mono text-[10.5px]">{d}</span>)}</dd></>) : null}
              {c.doc && /^https:\/\//.test(c.doc) ? (<><dt className="text-fg-3">Provider docs</dt><dd className="truncate"><a className="text-accent hover:underline" href={c.doc} target="_blank" rel="noreferrer noopener">{c.doc}</a></dd></>) : null}
            </dl>
            {c.limitations.length ? (
              <div className="border-t border-line px-4 py-2.5">
                <div className="eyebrow mb-1">Known limitations</div>
                <ul className="list-disc space-y-0.5 ps-4 text-xs text-fg-2">{c.limitations.map((l) => <li key={l}>{l}</li>)}</ul>
              </div>
            ) : null}
          </Panel>
        ))}
      </div>

      <Panel title="Models in use" description="Spend by model in the selected range" className="mt-4" actions={<Link to="/pricing" className="text-xs text-accent hover:underline">Prices</Link>}>
        {models.isPending ? <Skeleton className="m-4 h-24" /> : (
          <ul className="grid grid-cols-1 gap-px bg-line sm:grid-cols-2 xl:grid-cols-3">
            {[...(models.data?.points ?? [])].sort((a, b) => (nanoOrZero(b.confirmed_nano) > nanoOrZero(a.confirmed_nano) ? 1 : -1)).map((p) => (
              <li key={p.label ?? "null"} className="flex items-center justify-between bg-bg-1 px-4 py-2 text-xs">
                <Link to={`/analytics?group=model&model=${encodeURIComponent(p.label ?? "")}`} className="font-mono hover:underline">{p.label ?? "(unattributed)"}</Link>
                <Money nano={nanoOrZero(p.confirmed_nano)} />
              </li>
            ))}
          </ul>
        )}
      </Panel>
      {caps.data?.unavailable.length ? <p className="mt-3 text-[11px] text-fg-3">Unavailable on this server: {caps.data.unavailable.join(", ")}.</p> : null}
    </Page>
  );
}

function Cell({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return (
    <span className={cn("inline-flex items-center gap-1.5 text-xs", ok ? "text-fg-1" : "text-fg-3")}>
      {ok ? <Check className="size-3.5 text-ok" aria-label="yes" /> : <Minus className="size-3.5 text-fg-4" aria-label="no" />}
      {children}
    </span>
  );
}
