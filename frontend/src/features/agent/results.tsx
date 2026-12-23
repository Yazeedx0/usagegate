import { ArrowUpRight } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router";
import type { Overview, PeriodInput, Report } from "@/api/types";
import { assignColors, useChartTheme } from "@/charts/theme";
import { Money, Delta } from "@/design/data";
import { cn } from "@/lib/cn";
import { changeTenthsPercent, formatTenthsPercent, formatUsd, nano, nanoOrZero, shareTenths } from "@/lib/money";
import { T, type Lang } from "./i18n";
import type { StepState, TurnState } from "./store";

export function isOverview(d: unknown): d is Overview {
  return !!d && typeof d === "object" && "current" in d && "previous" in d;
}
export function isReport(d: unknown): d is Report {
  return !!d && typeof d === "object" && "points" in d && Array.isArray((d as Report).points);
}

/** Numbers inside RTL text keep LTR order. */
export function Ltr({ children, className }: { children: ReactNode; className?: string }) {
  return <bdi dir="ltr" className={cn("num", className)}>{children}</bdi>;
}

const GROUP_LABEL: Record<string, Record<Lang, string>> = {
  model: { en: "model", ar: "الموديل" },
  project: { en: "project", ar: "المشروع" },
  customer: { en: "customer", ar: "العميل" },
  provider: { en: "provider", ar: "المزوّد" },
  retry: { en: "attempt type", ar: "نوع المحاولة" },
  dimension: { en: "dimension", ar: "البُعد" },
};

/**
 * Deterministic narrative built only from tool results. No model text, no invented numbers:
 * every figure below is formatted from a value a backend tool returned.
 */
export function narrate(turn: TurnState): ReactNode[] {
  const lang = turn.lang;
  const out: ReactNode[] = [];
  const ov = turn.steps.map((s) => s.data).find(isOverview);
  if (ov) {
    const cur = nano(ov.current.confirmed_nano);
    const prev = nano(ov.previous.confirmed_nano);
    const ch = changeTenthsPercent(cur, prev);
    const compared = turn.steps.some((s) => s.tool === "compare");
    if (lang === "ar") {
      out.push(
        <>المصروف المؤكد خلال {turn.periodLabel === "Yesterday" ? "مبارح" : turn.periodLabel === "Today" ? "اليوم" : "الفترة"} كان <Ltr>{formatUsd(cur)}</Ltr>{compared || ch !== null ? <>، {ch !== null && ch >= 0n ? "بزيادة" : "بانخفاض"} <Ltr>{formatTenthsPercent(ch, false).replace("−", "")}</Ltr> عن الفترة السابقة (<Ltr>{formatUsd(prev)}</Ltr>)</> : null}.</>,
      );
    } else {
      out.push(
        <>Confirmed spending for {turn.periodLabel.toLowerCase()} was <Ltr>{formatUsd(cur)}</Ltr>{ch !== null ? <>, {ch >= 0n ? "up" : "down"} <Ltr>{formatTenthsPercent(ch, false).replace("−", "")}</Ltr> from <Ltr>{formatUsd(prev)}</Ltr> in the previous period of equal length</> : null}.</>,
      );
    }
    const unc = nanoOrZero(ov.current.uncertain_nano);
    if (unc > 0n && turn.steps.some((s) => s.tool === "uncertain" || s.tool === "summary" || s.tool === "compare")) {
      out.push(lang === "ar" ? <>في كمان <Ltr>{formatUsd(unc)}</Ltr> تكلفة غير مؤكدة لسا ما انحسمت، ومش محسوبة ضمن المصروف المؤكد.</> : <>A further <Ltr>{formatUsd(unc)}</Ltr> is uncertain exposure: potentially billable, not yet confirmed, and not included above.</>);
    }
    const cap = ov.capacity?.[0];
    if (cap && turn.steps.some((s) => s.tool === "budget")) {
      out.push(lang === "ar" ? <>المتبقي من ميزانية {cap.name}: <Ltr>{formatUsd(nano(cap.remaining_nano))}</Ltr> من أصل <Ltr>{formatUsd(nano(cap.limit_nano))}</Ltr>.</> : <>{cap.name} has <Ltr>{formatUsd(nano(cap.remaining_nano))}</Ltr> remaining of its <Ltr>{formatUsd(nano(cap.limit_nano))}</Ltr> limit in the current window.</>);
    } else if (turn.steps.some((s) => s.tool === "budget") && !cap) {
      out.push(lang === "ar" ? <>لحساب المتبقي، حدّد ميزانية معيّنة كسياق للسؤال.</> : <>To report remaining capacity, attach a specific budget as context; the organization-wide question has no single limit.</>);
    }
  }
  for (const step of turn.steps) {
    if (!isReport(step.data) || step.tool === "dimension") continue;
    const pts = [...step.data.points].filter((p) => p.confirmed_nano !== null).sort((a, b) => (nanoOrZero(b.confirmed_nano) > nanoOrZero(a.confirmed_nano) ? 1 : -1));
    const total = pts.reduce((s, p) => s + nanoOrZero(p.confirmed_nano), 0n);
    if (!pts.length || total === 0n) continue;
    if (step.tool === "retry") {
      const retry = nanoOrZero(pts.find((p) => p.label === "retry")?.confirmed_nano);
      const share = shareTenths(retry, total);
      out.push(lang === "ar" ? <>إعادة المحاولات كلّفت <Ltr>{formatUsd(retry)}</Ltr> (<Ltr>{formatTenthsPercent(share, false)}</Ltr> من تكلفة المحاولات).</> : <>Retried attempts cost <Ltr>{formatUsd(retry)}</Ltr>, <Ltr>{formatTenthsPercent(share, false)}</Ltr> of posted attempt cost.</>);
      continue;
    }
    const top = pts[0]!;
    const share = shareTenths(nanoOrZero(top.confirmed_nano), total);
    const g = GROUP_LABEL[step.tool]?.[lang] ?? step.tool;
    out.push(
      lang === "ar"
        ? <>أعلى {g}: <Ltr>{top.label ?? "غير منسوب"}</Ltr> بتكلفة <Ltr>{formatUsd(nano(top.confirmed_nano))}</Ltr> (<Ltr>{formatTenthsPercent(share, false)}</Ltr>).</>
        : <>Largest {g}: <Ltr>{top.label ?? "unattributed"}</Ltr> at <Ltr>{formatUsd(nano(top.confirmed_nano))}</Ltr> (<Ltr>{formatTenthsPercent(share, false)}</Ltr> of the period).</>,
    );
  }
  const sim = turn.steps.find((s) => s.tool === "simulate")?.data as { estimate_nano?: string; volume_percent?: number; assumption?: string } | undefined;
  if (sim?.estimate_nano) {
    out.push(lang === "ar" ? <>لو صار الاستخدام <Ltr>{sim.volume_percent}%</Ltr> من الحالي، التقدير <Ltr>{formatUsd(nano(sim.estimate_nano))}</Ltr> لنفس الفترة (بفرض نفس الأسعار والتوزيع).</> : <>At <Ltr>{sim.volume_percent}%</Ltr> of current volume, the same period would cost about <Ltr>{formatUsd(nano(sim.estimate_nano))}</Ltr>, assuming {sim.assumption?.toLowerCase() ?? "constant rates and mix"}.</>);
  }
  const fc = turn.steps.find((s) => s.tool === "forecast")?.data as { available?: boolean; estimated_days?: number | null; reason?: string } | undefined;
  if (fc) {
    if (fc.available === false) out.push(lang === "ar" ? <>ما في بيانات كافية للتوقّع: يلزم ميزانية واحدة محددة و٧ أيام نشاط كاملة على الأقل.</> : <>No runway estimate: {fc.reason?.toLowerCase()}.</>);
    else if (fc.estimated_days !== undefined && fc.estimated_days !== null) out.push(lang === "ar" ? <>بالمعدّل اليومي الحالي، الميزانية بتكفي حوالي <Ltr>{fc.estimated_days}</Ltr> يوم.</> : <>At the mean daily rate of the period, remaining capacity lasts about <Ltr>{fc.estimated_days}</Ltr> days.</>);
  }
  return out;
}

export function SummaryTable({ ov, lang }: { ov: Overview; lang: Lang }) {
  const t = T[lang];
  const rows: [string, ReactNode, ReactNode, ReactNode][] = [
    [t.confirmed, <Money nano={nano(ov.current.confirmed_nano)} />, <Money nano={nano(ov.previous.confirmed_nano)} />, <Delta tenths={changeTenthsPercent(nano(ov.current.confirmed_nano), nano(ov.previous.confirmed_nano))} />],
    [t.requests, <span className="num">{ov.current.requests.toLocaleString("en-US")}</span>, <span className="num">{ov.previous.requests.toLocaleString("en-US")}</span>, <Delta tenths={changeTenthsPercent(BigInt(ov.current.requests), ov.previous.requests ? BigInt(ov.previous.requests) : null)} />],
    [t.denied, <span className="num">{ov.current.denied}</span>, <span className="num">{ov.previous.denied}</span>, null],
    [t.uncertain, <Money nano={nano(ov.current.uncertain_nano)} />, <Money nano={nano(ov.previous.uncertain_nano)} />, null],
    [t.provisional, <Money nano={nano(ov.current.provisional_nano)} />, <Money nano={nano(ov.previous.provisional_nano)} />, null],
  ];
  return (
    <table className="w-full text-xs" dir={lang === "ar" ? "rtl" : "ltr"}>
      <thead>
        <tr className="text-fg-3">
          <th className="py-1.5 text-start font-[500]" />
          <th className="py-1.5 text-end font-[500]">{t.current}</th>
          <th className="py-1.5 text-end font-[500]">{t.previous}</th>
          <th className="w-16 py-1.5 text-end font-[500]">{t.change}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(([label, a, b, c]) => (
          <tr key={label} className="border-t border-line/70">
            <td className="py-1.5 text-fg-2">{label}</td>
            <td className="py-1.5 text-end text-fg-1" dir="ltr">{a}</td>
            <td className="py-1.5 text-end text-fg-3" dir="ltr">{b}</td>
            <td className="py-1.5 text-end" dir="ltr">{c}</td>
          </tr>
        ))}
        {ov.capacity?.[0] ? (
          <tr className="border-t border-line/70">
            <td className="py-1.5 text-fg-2">{t.remaining} · {ov.capacity[0].name}</td>
            <td className="py-1.5 text-end" dir="ltr"><Money nano={nano(ov.capacity[0].remaining_nano)} /></td>
            <td className="py-1.5 text-end text-fg-3" dir="ltr">/ <Money nano={nano(ov.capacity[0].limit_nano)} digits={0} /></td>
            <td />
          </tr>
        ) : null}
      </tbody>
    </table>
  );
}

export function ReportBars({ report, tool, lang, period, max = 6 }: { report: Report; tool: string; lang: Lang; period: PeriodInput; max?: number }) {
  const theme = useChartTheme();
  const isUnits = tool === "dimension";
  const value = (p: Report["points"][number]) => (isUnits ? BigInt(p.units ?? "0") : nanoOrZero(p.confirmed_nano));
  const pts = [...report.points].sort((a, b) => (value(b) > value(a) ? 1 : value(b) < value(a) ? -1 : 0));
  const total = pts.reduce((s, p) => s + value(p), 0n);
  const shown = pts.slice(0, max);
  const rest = pts.slice(max).reduce((s, p) => s + value(p), 0n);
  const colors = assignColors(theme, pts.map((p) => p.label ?? "(unattributed)"));
  const top = shown[0] ? value(shown[0]) : 1n;
  if (!pts.length) return <p className="py-2 text-xs text-fg-3">{T[lang].noData}</p>;
  const link = (label: string | null) => {
    if (!label || isUnits || tool === "retry") return null;
    const params = new URLSearchParams({ from: period.start, to: period.end, group: tool });
    if (tool === "model") params.set("model", label);
    else if (tool === "provider") params.set("provider", label);
    else { params.set("tag", tool); params.set("value", label); }
    return `/analytics?${params}`;
  };
  return (
    <div>
      <ul className="space-y-1.5" dir="ltr">
        {shown.map((p) => {
          const v = value(p);
          const label = p.label ?? "(unattributed)";
          const href = link(p.label);
          const width = top > 0n ? Number((v * 1000n) / top) / 10 : 0;
          return (
            <li key={label} className="grid grid-cols-[minmax(0,9rem)_1fr_auto] items-center gap-2 text-xs">
              {href ? <Link to={href} className="truncate text-fg-1 hover:underline" title={label}>{label}</Link> : <span className="truncate text-fg-1" title={label}>{label}</span>}
              <div className="h-2 overflow-hidden rounded-[3px] bg-bg-3">
                <div className="h-full rounded-[3px]" style={{ width: `${Math.max(1.5, width)}%`, background: tool === "retry" ? (label === "retry" ? theme.warn : theme.confirmed) : colors.get(label) }} />
              </div>
              <span className="num w-[7.5rem] text-end text-fg-1">
                {isUnits ? `${v.toLocaleString("en-US")} units` : formatUsd(v)}
                <span className="ms-1.5 text-fg-3">{formatTenthsPercent(shareTenths(v, total), false)}</span>
              </span>
            </li>
          );
        })}
        {rest > 0n ? <li className="text-[11px] text-fg-3">+ {pts.length - max} more · {isUnits ? rest.toString() : formatUsd(rest)}</li> : null}
      </ul>
      <p className="mt-2 text-[10.5px] text-fg-4">{report.coverage}</p>
    </div>
  );
}

export function StepResult({ step, turn }: { step: StepState; turn: TurnState }) {
  const d = step.data;
  const lang = turn.lang;
  if (isOverview(d)) return <SummaryTable ov={d} lang={lang} />;
  if (isReport(d)) return <ReportBars report={d} tool={step.tool} lang={lang} period={turn.period} />;
  if (d && typeof d === "object" && "estimate_nano" in d) {
    const s = d as { estimate_nano: string; volume_percent: number; assumption: string };
    return (
      <div className="text-xs">
        <div className="flex items-baseline justify-between"><span className="text-fg-2">Estimate at {s.volume_percent}% volume</span><Money nano={nano(s.estimate_nano)} className="text-sm text-fg-1" /></div>
        <p className="mt-1 text-fg-3">Assumption: {s.assumption}. This is arithmetic on recorded spend, not a forecast model.</p>
      </div>
    );
  }
  if (d && typeof d === "object" && ("estimated_days" in d || "available" in d)) {
    const f = d as { available?: boolean; reason?: string; estimated_days?: number | null; history_days?: number; daily_range_nano?: string[]; assumption?: string };
    if (f.available === false) return <p className="text-xs text-fg-3">Not available: {f.reason}.</p>;
    return (
      <div className="grid grid-cols-3 gap-3 text-xs">
        <div><div className="text-fg-3">Runway</div><div className="num text-sm text-fg-1">{f.estimated_days ?? "—"} days</div></div>
        <div><div className="text-fg-3">History</div><div className="num text-sm text-fg-1">{f.history_days} days</div></div>
        <div><div className="text-fg-3">Daily range</div><div className="num text-sm text-fg-1">{formatUsd(nano(f.daily_range_nano?.[0]), { compact: true })}–{formatUsd(nano(f.daily_range_nano?.[1]), { compact: true })}</div></div>
        <p className="col-span-3 text-fg-3">{f.assumption}</p>
      </div>
    );
  }
  if (d && typeof d === "object" && "totals" in d && "channels" in d) {
    const diag = d as { totals: Record<string, number>; channels: { target: string; enabled: boolean; delivery: { failed?: number } }[] };
    return (
      <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-4">
        <div><div className="text-fg-3">Alerts</div><div className="num text-sm text-fg-1">{diag.totals.alerts ?? 0}</div></div>
        <div><div className="text-fg-3">Delivered</div><div className="num text-sm text-fg-1">{diag.totals.delivered ?? 0}</div></div>
        <div><div className="text-fg-3">Failed attempts</div><div className="num text-sm text-fg-1">{diag.totals.failed_attempts ?? 0}</div></div>
        <div><div className="text-fg-3">Pending redrives</div><div className="num text-sm text-fg-1">{diag.totals.pending_redrives ?? 0}</div></div>
      </div>
    );
  }
  if (d && typeof d === "object" && "estimates" in d) {
    const estimates = (d as { estimates: { evidence_id: string; reservation_id: string; amount_nano: string; source: string }[] }).estimates;
    return estimates.length ? (
      <ul className="space-y-1 text-xs">
        {estimates.slice(0, 5).map((e) => (
          <li key={e.evidence_id} className="flex items-center justify-between gap-2 border-t border-line/60 pt-1 first:border-0 first:pt-0">
            <Link to={`/requests?id=${e.reservation_id}`} className="font-mono text-accent hover:underline">{e.reservation_id.slice(0, 8)}…</Link>
            <span className="text-fg-3">{e.source}</span>
            <Money nano={nano(e.amount_nano)} />
          </li>
        ))}
      </ul>
    ) : <p className="text-xs text-fg-3">No E2 client estimates in this period.</p>;
  }
  if (d && typeof d === "object" && "runs" in d) {
    const runs = (d as { runs: { target: string; outcome: string }[] }).runs;
    return runs.length ? (
      <ul className="space-y-1 text-xs">{runs.map((r) => <li key={r.target} className="flex justify-between"><span className="font-mono">{r.target}</span><span className="text-fg-3">{r.outcome}</span></li>)}</ul>
    ) : <p className="text-xs text-fg-3">No billing imports in this period.</p>;
  }
  return null;
}

export function EvidenceLink({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link to={to} className="inline-flex items-center gap-0.5 text-xs text-accent hover:underline">
      {children}<ArrowUpRight className="size-3" />
    </Link>
  );
}
