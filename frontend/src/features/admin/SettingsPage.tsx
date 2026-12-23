import { Monitor, Moon, Sun } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { describeError } from "@/api/errors";
import { useCapabilities, useFinancialMutation, useRecords } from "@/api/queries";
import type { AuditRow, OrganizationRow } from "@/api/types";
import { useSession } from "@/auth/session";
import { IdChip, KeyValue } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Button, Field, Input, Segmented, Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { ErrorState } from "@/design/states";
import { fmtFull } from "@/lib/time";
import { useUi, type ThemePref } from "@/state/ui";

export function SettingsPage() {
  const api = useApi();
  const { identity, isAdmin } = useSession();
  const orgs = useRecords("organizations", { limit: 5 }, { enabled: isAdmin });
  const history = useRecords("audit", { q: '"resource": "organization"', limit: 5 }, { enabled: isAdmin });
  const caps = useCapabilities();
  const org = orgs.data?.items[0] as OrganizationRow | undefined;
  const orgVersion = ((history.data?.items ?? []) as AuditRow[]).filter((r) => r.resource === "organization").reduce((m, r) => Math.max(m, r.version), 0);
  const theme = useUi((s) => s.theme);
  const setTheme = useUi((s) => s.setTheme);
  const density = useUi((s) => s.density);
  const setDensity = useUi((s) => s.setDensity);
  const designPreview = useUi((s) => s.designPreview);
  const setDesignPreview = useUi((s) => s.setDesignPreview);

  return (
    <Page>
      <PageHeader title="Settings" description="Organization, account and console preferences." />
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Panel title="Organization">
          {!isAdmin ? <p className="p-4 text-xs text-fg-3">Administrator role required.</p> : orgs.isError ? <ErrorState error={orgs.error} compact /> : orgs.isPending ? <Skeleton className="m-4 h-24" /> : org ? (
            <div className="space-y-4 p-4">
              <KeyValue cols={1} items={[
                ["Organization ID", <IdChip id={org.org_id} short={false} />],
                ["Created", fmtFull(org.created_at)],
                ["Admissions", org.admission_paused ? <Badge tone="danger">paused</Badge> : <Badge tone="ok">accepting</Badge>],
                ["Uncertain resolution delay", `${Math.round(org.uncertain_settle_after_seconds / 3600).toLocaleString("en-US")} h before provisional settlement`],
              ]} />
              <RenameOrg current={org.name} version={orgVersion} />
            </div>
          ) : null}
        </Panel>
        <Panel title="Your account">
          <div className="space-y-4 p-4">
            <KeyValue cols={1} items={[["Login", identity?.login], ["Role", identity?.role], ["Scope", identity?.subtree ? <IdChip id={identity.subtree} /> : "whole organization"]]} />
            <ChangePassword />
          </div>
        </Panel>
        <Panel title="Appearance">
          <div className="space-y-4 p-4">
            <div className="flex items-center justify-between gap-3"><span className="text-sm text-fg-2">Theme</span>
              <Segmented label="Theme" value={theme} onChange={(t: ThemePref) => setTheme(t)} options={[{ value: "system", label: <span className="flex items-center gap-1"><Monitor className="size-3.5" />System</span> }, { value: "light", label: <span className="flex items-center gap-1"><Sun className="size-3.5" />Light</span> }, { value: "dark", label: <span className="flex items-center gap-1"><Moon className="size-3.5" />Dark</span> }]} />
            </div>
            <div className="flex items-center justify-between gap-3"><span className="text-sm text-fg-2">Table density</span>
              <Segmented label="Density" value={density} onChange={setDensity} options={[{ value: "comfortable", label: "Comfortable" }, { value: "compact", label: "Compact" }]} />
            </div>
            <div className="flex items-center justify-between gap-3"><span className="text-sm text-fg-2">Design preview <span className="block text-[11px] text-fg-4">Finance direction. Off by default.</span></span>
              <Segmented label="Design preview" value={designPreview ? "on" : "off"} onChange={(v) => setDesignPreview(v === "on")} options={[{ value: "off", label: "Off" }, { value: "on", label: "On" }]} />
            </div>
            <p className="text-[11px] text-fg-4"><Link to="/design-lab" className="text-accent underline underline-offset-2">Open the Design Lab</Link> to compare the four directions before you decide.</p>
            <p className="text-[11px] text-fg-4">Preferences are stored in this browser only. No credentials or financial data are kept in local storage.</p>
          </div>
        </Panel>
        <Panel title="Enforcement & agent">
          {caps.isPending ? <Skeleton className="m-4 h-24" /> : caps.isError ? <ErrorState error={caps.error} compact /> : (
            <div className="p-4">
              <KeyValue cols={1} items={[
                ["Failure policies", caps.data.failure_policies.map((p) => <Badge key={p} className="me-1">{p.replace("_", "-")}</Badge>)],
                ["Client offline leases", caps.data.client_lease ? "available" : "not available"],
                ["FinOps agent planner", caps.data.metered_model ? <Badge tone="ok">configured</Badge> : <Badge tone="warn">not configured</Badge>],
                ["Billing imports", caps.data.billing.length ? caps.data.billing.join(", ") : "manual only"],
                ["Console data source", api.mode === "demo" ? <Badge tone="provisional">demo adapter (synthetic)</Badge> : "live server API"],
              ]} />
              <p className="mt-3 text-[11px] text-fg-4">Fail-open is never enabled from the console. The agent planner and its spending limit are configured by the operator.</p>
            </div>
          )}
        </Panel>
      </div>
    </Page>
  );
}

function RenameOrg({ current, version }: { current: string; version: number }) {
  const api = useApi();
  const [name, setName] = useState(current);
  const [reason, setReason] = useState("");
  const m = useFinancialMutation(() => api.renameOrganization({ version, reason: reason.trim(), name: name.trim() }), ["organizations", "audit"]);
  return (
    <form className="space-y-2 border-t border-line pt-3" onSubmit={(e) => { e.preventDefault(); m.mutate(undefined, { onSuccess: () => { toast.success("Organization renamed"); setReason(""); }, onError: (err) => toast.error("Rename failed", { description: describeError(err) }) }); }}>
      <Field label="Display name" htmlFor="o-n"><Input id="o-n" value={name} onChange={(e) => setName(e.target.value)} /></Field>
      <Field label="Reason" htmlFor="o-r"><Input id="o-r" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
      <div className="flex justify-end"><Button size="sm" type="submit" variant="secondary" loading={m.isPending} disabled={!name.trim() || name.trim() === current || reason.trim().length < 3}>Rename</Button></div>
    </form>
  );
}

function ChangePassword() {
  const api = useApi();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const mismatch = again.length > 0 && next !== again;
  const submit = async () => {
    setBusy(true);
    try {
      await api.changePassword(current, next);
      toast.success("Password changed", { description: "Other sessions for your login were signed out." });
      setCurrent(""); setNext(""); setAgain("");
    } catch (e) {
      toast.error("Password not changed", { description: describeError(e) });
    } finally {
      setBusy(false);
    }
  };
  return (
    <form className="space-y-2 border-t border-line pt-3" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
      <input type="text" name="username" autoComplete="username" className="hidden" readOnly value="" />
      <Field label="Current password" htmlFor="p-c"><Input id="p-c" type="password" autoComplete="current-password" value={current} onChange={(e) => setCurrent(e.target.value)} /></Field>
      <Field label="New password" htmlFor="p-n" hint="At least 14 characters"><Input id="p-n" type="password" autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} /></Field>
      <Field label="Repeat new password" htmlFor="p-a" error={mismatch ? "Passwords differ" : undefined}><Input id="p-a" type="password" autoComplete="new-password" value={again} onChange={(e) => setAgain(e.target.value)} /></Field>
      <div className="flex justify-end"><Button size="sm" type="submit" variant="secondary" loading={busy} disabled={!current || next.length < 14 || next !== again}>Change password</Button></div>
    </form>
  );
}
