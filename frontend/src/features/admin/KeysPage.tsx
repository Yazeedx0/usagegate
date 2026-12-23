import type { ColumnDef } from "@tanstack/react-table";
import { KeyRound, Plus, RotateCw, ShieldOff, TriangleAlert } from "lucide-react";
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { UnsupportedError, describeError } from "@/api/errors";
import { useFinancialMutation, useRecords } from "@/api/queries";
import type { CredentialRow } from "@/api/types";
import { DataTable } from "@/design/DataTable";
import { copyText } from "@/design/data";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Modal } from "@/design/overlay";
import { Button, Field, Input } from "@/design/primitives";
import { Badge } from "@/design/status";
import { ErrorState, UnsupportedState } from "@/design/states";
import { fmtDate, fmtFull, relative } from "@/lib/time";
import { useBudgetNodes } from "../shared/filters";

const SCOPES = [
  { value: "admit", label: "Admit", help: "Request admission decisions (SDK runtime)" },
  { value: "ingest", label: "Ingest", help: "Report attempt outcomes and usage" },
  { value: "read", label: "Read", help: "Read analytics and records" },
  { value: "admin", label: "Admin", help: "Manage budgets, keys and settings" },
  { value: "budget_admin", label: "Budget admin", help: "Manage budgets and policy thresholds only" },
  { value: "customer_admin", label: "Customer admin", help: "Manage customer plans and identities" },
  { value: "pricing_admin", label: "Pricing admin", help: "Review and activate price catalogs" },
  { value: "reconciliation_admin", label: "Reconciliation admin", help: "Import billing evidence and recovery" },
  { value: "credential_admin", label: "Credential admin", help: "Issue and revoke API keys" },
  { value: "notification_admin", label: "Notification admin", help: "Manage notification channels and redrive" },
  { value: "agent_admin", label: "Agent admin", help: "Prepare and decide agent proposals" },
  { value: "operations_admin", label: "Operations admin", help: "Inspect background jobs" },
] as const;

export function KeysPage() {
  const keys = useRecords("credentials", { limit: 200 });
  const { byId } = useBudgetNodes();
  const [issuing, setIssuing] = useState<CredentialRow | null | false>(false);
  const [revoking, setRevoking] = useState<CredentialRow | null>(null);
  const rows = (keys.data?.items ?? []) as CredentialRow[];
  const columns = useMemo<ColumnDef<CredentialRow, unknown>[]>(
    () => [
      { id: "key", header: "Key ID", accessorFn: (r) => r.key_id, size: 170, cell: ({ row }) => <span className="flex items-center gap-1.5 font-mono text-xs"><KeyRound className="size-3.5 text-fg-3" />{row.original.key_id}</span> },
      { id: "status", header: "Status", accessorFn: (r) => (r.revoked_at ? "revoked" : r.expires_at && Date.parse(r.expires_at) < Date.now() ? "expired" : "active"), size: 100, cell: ({ getValue }) => <Badge tone={getValue() === "active" ? "ok" : getValue() === "revoked" ? "danger" : "warn"}>{getValue() as string}</Badge> },
      { id: "scopes", header: "Scopes", accessorFn: (r) => r.scopes.join(","), size: 200, cell: ({ row }) => <span className="flex flex-wrap gap-1">{row.original.scopes.map((s) => <Badge key={s} tone={s === "admin" ? "warn" : "neutral"}>{s}</Badge>)}</span> },
      { id: "subtree", header: "Budget subtree", accessorFn: (r) => r.node_subtree ?? "", size: 150, cell: ({ row }) => (row.original.node_subtree ? byId.get(row.original.node_subtree)?.name ?? row.original.node_subtree.slice(0, 8) : <span className="text-fg-3">whole organization</span>) },
      { id: "created", header: "Created", accessorFn: (r) => r.created_at, size: 120, cell: ({ row }) => <span title={fmtFull(row.original.created_at)}>{fmtDate(row.original.created_at)}</span> },
      { id: "expires", header: "Expires", accessorFn: (r) => r.expires_at ?? "", size: 120, cell: ({ row }) => (row.original.expires_at ? relative(row.original.expires_at) : <span className="text-fg-3">never</span>) },
      {
        id: "actions", header: "", size: 180, enableSorting: false,
        cell: ({ row }) => row.original.revoked_at ? <span className="text-[11px] text-fg-3">revoked {relative(row.original.revoked_at)}</span> : (
          <span className="flex justify-end gap-1">
            <Button size="xs" variant="ghost" icon={<RotateCw className="size-3" />} onClick={() => setIssuing(row.original)}>Rotate</Button>
            <Button size="xs" variant="ghost" className="text-danger" icon={<ShieldOff className="size-3" />} onClick={() => setRevoking(row.original)}>Revoke</Button>
          </span>
        ),
      },
    ],
    [byId],
  );
  return (
    <Page wide>
      <PageHeader title="API keys" description="Credentials for SDKs and automation. Secrets are shown once, at creation, and never stored by the console." actions={<Button size="sm" variant="primary" icon={<Plus className="size-3.5" />} onClick={() => setIssuing(null)}>Create key</Button>} />
      <Panel>
        {keys.isError ? <ErrorState error={keys.error} retry={() => void keys.refetch()} /> : (
          <DataTable label="API keys" data={rows} columns={columns} loading={keys.isPending} rowId={(r) => r.key_id} dense empty="No API keys." />
        )}
      </Panel>
      {issuing !== false ? <IssueDialog replaces={issuing} onClose={() => setIssuing(false)} /> : null}
      {revoking ? <RevokeDialog row={revoking} onClose={() => setRevoking(null)} /> : null}
    </Page>
  );
}

function IssueDialog({ replaces, onClose }: { replaces: CredentialRow | null; onClose: () => void }) {
  const api = useApi();
  const { nodes } = useBudgetNodes();
  const [scopes, setScopes] = useState<string[]>(replaces?.scopes ?? ["admit", "ingest"]);
  const [subtree, setSubtree] = useState(replaces?.node_subtree ?? "");
  const [expires, setExpires] = useState("");
  const [reason, setReason] = useState("");
  const [secret, setSecret] = useState<Record<string, string> | null>(null);
  const [error, setError] = useState<unknown>(null);
  const m = useFinancialMutation(() => api.issueCredential({ version: 0, reason: reason.trim(), scopes, subtree: subtree || null, expires: expires ? new Date(expires).toISOString() : null, replaces: replaces?.key_id ?? null }), ["credentials", "audit"]);
  if (secret) {
    const token = secret.token ?? secret.key ?? Object.values(secret).join(".");
    return (
      <Modal open onOpenChange={(o) => { if (!o) { setSecret(null); onClose(); } }} title="Copy your new key now" description="This is the only time the secret is shown. UsageGate stores only a verifier.">
        <div className="space-y-3">
          <div className="flex items-center gap-2 rounded-md border border-line bg-inset p-2"><code className="min-w-0 flex-1 break-all font-mono text-xs">{token}</code><Button size="xs" variant="secondary" onClick={() => copyText(token, "Key copied")}>Copy</Button></div>
          {replaces ? <p className="text-xs text-fg-2">The replaced key <span className="font-mono">{replaces.key_id}</span> was revoked atomically by the server before this key was issued.</p> : null}
          <div className="flex justify-end"><Button variant="primary" onClick={() => { setSecret(null); onClose(); }}>I have stored it</Button></div>
        </div>
      </Modal>
    );
  }
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={replaces ? `Rotate ${replaces.key_id}` : "Create API key"} description="Grant the narrowest scopes and subtree that the workload needs." width="max-w-lg">
      {error instanceof UnsupportedError ? (
        <div className="space-y-3">
          <UnsupportedState gap={error.gap} title="Key issuance is unavailable on this server">
            {error.message}
          </UnsupportedState>
          <div className="flex justify-end"><Button variant="ghost" onClick={onClose}>Close</Button></div>
        </div>
      ) : (
        <div className="space-y-3">
          <fieldset>
            <legend className="mb-1 text-xs font-[550] text-fg-2">Scopes</legend>
            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
              {SCOPES.map((s) => (
                <label key={s.value} className="flex items-start gap-2 rounded-md border border-line px-2.5 py-1.5 text-xs">
                  <input type="checkbox" className="mt-0.5 accent-[var(--accent)]" checked={scopes.includes(s.value)} onChange={(e) => setScopes((cur) => (e.target.checked ? [...cur, s.value] : cur.filter((x) => x !== s.value)))} />
                  <span><span className="font-[560] text-fg-1">{s.label}</span><span className="block text-fg-3">{s.help}</span></span>
                </label>
              ))}
            </div>
          </fieldset>
          {scopes.includes("admin") ? <p className="flex gap-1.5 text-xs text-warn"><TriangleAlert className="mt-px size-3.5" />Admin keys can change budgets and issue other keys.</p> : null}
          <Field label="Restrict to budget subtree" htmlFor="k-sub"><select id="k-sub" value={subtree} onChange={(e) => setSubtree(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm"><option value="">Whole organization</option>{nodes.map((n) => <option key={n.node_id} value={n.node_id}>{n.name}</option>)}</select></Field>
          <Field label="Expires (optional)" htmlFor="k-exp"><Input id="k-exp" type="date" value={expires} onChange={(e) => setExpires(e.target.value)} /></Field>
          <Field label="Reason" htmlFor="k-r"><Input id="k-r" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Production worker for AI Tutor" /></Field>
          {error ? <p role="alert" className="text-xs text-danger">{describeError(error)}</p> : null}
          <div className="flex justify-end gap-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" disabled={!scopes.length || reason.trim().length < 3} loading={m.isPending} onClick={() => { setError(null); m.mutate(undefined, { onSuccess: (r) => setSecret(r), onError: (e) => setError(e) }); }}>{replaces ? "Issue replacement" : "Create key"}</Button></div>
        </div>
      )}
    </Modal>
  );
}

function RevokeDialog({ row, onClose }: { row: CredentialRow; onClose: () => void }) {
  const api = useApi();
  const [reason, setReason] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const m = useFinancialMutation(() => api.revokeCredential(row.key_id, { version: 0, reason: reason.trim() }), ["credentials", "audit"]);
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={`Revoke ${row.key_id}`} description="Takes effect immediately on this server; cached verifications are evicted. Workloads using it will fail closed.">
      <div className="space-y-3">
        <Field label="Reason" htmlFor="rv-r"><Input id="rv-r" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
        <Field label={`Type ${row.key_id} to confirm`} htmlFor="rv-c"><Input id="rv-c" className="font-mono" value={confirm} onChange={(e) => setConfirm(e.target.value)} autoComplete="off" /></Field>
        {error ? <p role="alert" className="text-xs text-danger">{error}</p> : null}
        <div className="flex justify-end gap-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="danger" disabled={confirm !== row.key_id || reason.trim().length < 3} loading={m.isPending} onClick={() => m.mutate(undefined, { onSuccess: () => { toast.success("Key revoked"); onClose(); }, onError: (e) => setError(describeError(e)) })}>Revoke key</Button></div>
      </div>
    </Modal>
  );
}
