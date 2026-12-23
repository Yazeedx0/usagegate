import type { AlertRow } from "@/api/types";
import type { Tone } from "@/design/status";
import { formatUsd, nano } from "@/lib/money";

const asNano = (v: unknown) => (typeof v === "string" || typeof v === "number" ? nano(String(v)) : null);

/** Human description of an alert from its recorded payload only. */
export function alertTitle(a: AlertRow): { kind: string; title: string; tone: Tone; question: string; severity: "critical" | "warning" | "info" } {
  const p = a.payload ?? {};
  switch (a.kind) {
    case "exhausted": {
      const limit = asNano(p.limit);
      return {
        kind: "Budget exhausted",
        title: `Budget reached 100% of its ${formatUsd(limit)} limit${p.scope ? ` for ${String(p.scope)}` : ""}. Strict scopes now deny admission.`,
        tone: "danger",
        severity: "critical",
        question: "Which budget is exhausted, what consumed it, and what are my options?",
      };
    }
    case "threshold": {
      const limit = asNano(p.limit);
      const spent = asNano(p.spent);
      return {
        kind: "Threshold crossed",
        title: `Utilization crossed ${p.threshold ? `${String(p.threshold)}%` : "the alert threshold"}: ${formatUsd(spent)} of ${formatUsd(limit)} confirmed.`,
        tone: "warn",
        severity: "warning",
        question: "Why did this budget cross its alert threshold, and how much is left?",
      };
    }
    case "discrepancy": {
      const delta = asNano(p.delta);
      return {
        kind: "Billing discrepancy",
        title: `Provider billing differs from internal accounting by ${formatUsd(delta, { signed: true })}${p.target ? ` (${String(p.target)})` : ""}.`,
        tone: "info",
        severity: "warning",
        question: "Explain the latest reconciliation discrepancy.",
      };
    }
    case "catalog_failure":
      return { kind: "Pricing sync failed", title: "The price catalog synchronization failed. Active prices are unchanged.", tone: "warn", severity: "warning", question: "What happened with pricing synchronization?" };
    default:
      return { kind: a.kind, title: `Alert ${a.kind}`, tone: "neutral", severity: "info", question: `Explain the ${a.kind} alert.` };
  }
}
