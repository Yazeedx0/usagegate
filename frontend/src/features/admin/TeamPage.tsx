import { useQuery, useQueryClient } from "@tanstack/react-query";
import { MonitorSmartphone, Plus, UserRound } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { useApi } from "@/api/context";
import { describeError, isApiError } from "@/api/errors";
import { keys, useOrg } from "@/api/queries";
import type { UserRow } from "@/api/types";
import { useSession } from "@/auth/session";
import { Page, PageHeader, Panel } from "@/design/layout";
import { Modal } from "@/design/overlay";
import { Button, Field, Input, Skeleton } from "@/design/primitives";
import { Badge } from "@/design/status";
import { EmptyState, ErrorState } from "@/design/states";
import { relative } from "@/lib/time";
import { useBudgetNodes } from "../shared/filters";

export function TeamPage() {
  const api = useApi();
  const org = useOrg();
  const { identity } = useSession();
  const users = useQuery({ queryKey: keys.users(org), queryFn: () => api.users() });
  const sessions = useQuery({ queryKey: keys.sessions(org), queryFn: () => api.sessions() });
  const client = useQueryClient();
  const { byId } = useBudgetNodes();
  const [editing, setEditing] = useState<UserRow | null | false>(false);
  const revoke = async (id: string) => {
    try {
      await api.revokeSession(id);
      toast.success("Session signed out");
      void client.invalidateQueries({ queryKey: keys.sessions(org) });
    } catch (e) {
      toast.error("Could not revoke session", { description: describeError(e) });
    }
  };
  return (
    <Page>
      <PageHeader title="Team & access" description="Console users of this organization. Viewers can be limited to a budget subtree; administrators manage budgets and settings." actions={<Button size="sm" variant="primary" icon={<Plus className="size-3.5" />} onClick={() => setEditing(null)}>Add user</Button>} />
      <Panel title="Users" className="mb-4" bodyClassName="overflow-x-auto">
        {users.isError ? <ErrorState error={users.error} retry={() => void users.refetch()} /> : users.isPending ? <Skeleton className="m-4 h-24" /> : (users.data ?? []).length === 0 ? <EmptyState compact title="No users" /> : (
          <table className="w-full text-[13px]">
            <thead><tr className="border-b border-line text-xs text-fg-3"><th className="px-4 py-2 text-start font-[550]">Login</th><th className="px-3 py-2 text-start font-[550]">Role</th><th className="px-3 py-2 text-start font-[550]">Scope</th><th className="px-3 py-2 text-start font-[550]">Status</th><th className="px-4 py-2" /></tr></thead>
            <tbody>
              {(users.data ?? []).map((u) => (
                <tr key={u.login} className="border-b border-line/60">
                  <td className="px-4 py-2"><span className="flex items-center gap-2"><UserRound className="size-4 text-fg-3" />{u.login}{u.login === identity?.login ? <Badge tone="accent">you</Badge> : null}</span></td>
                  <td className="px-3 py-2"><Badge tone={u.role === "admin" ? "warn" : "neutral"}>{u.role}</Badge></td>
                  <td className="px-3 py-2 text-xs">{u.subtree ? byId.get(u.subtree)?.name ?? u.subtree.slice(0, 8) : <span className="text-fg-3">whole organization</span>}</td>
                  <td className="px-3 py-2">{u.enabled ? <Badge tone="ok">enabled</Badge> : <Badge>disabled</Badge>}</td>
                  <td className="px-4 py-2 text-end"><Button size="xs" variant="ghost" onClick={() => setEditing(u)}>Edit</Button></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>
      <Panel title="Your active sessions" description="Browser sessions for your login. Session cookies are HttpOnly and never readable by this page.">
        {sessions.isError ? <ErrorState error={sessions.error} compact /> : sessions.isPending ? <Skeleton className="m-4 h-12" /> : (
          <ul className="divide-y divide-line/60">
            {(sessions.data ?? []).map((s) => (
              <li key={s.public_id} className="flex items-center justify-between gap-3 px-4 py-2 text-xs">
                <span className="flex items-center gap-2"><MonitorSmartphone className="size-4 text-fg-3" /><span><span className="font-mono text-fg-1">{s.public_id.slice(0, 8)}</span>{s.public_id === identity?.session ? <Badge tone="accent" className="ms-1.5">this browser</Badge> : null}<span className="block text-fg-3">signed in {relative(s.issued)} · last seen {relative(s.seen)}</span></span></span>
                {s.public_id !== identity?.session ? <Button size="xs" variant="ghost" onClick={() => void revoke(s.public_id)}>Sign out</Button> : null}
              </li>
            ))}
          </ul>
        )}
      </Panel>
      {editing !== false ? <UserDialog user={editing} onClose={() => setEditing(false)} /> : null}
    </Page>
  );
}

function UserDialog({ user, onClose }: { user: UserRow | null; onClose: () => void }) {
  const api = useApi();
  const org = useOrg();
  const client = useQueryClient();
  const { nodes } = useBudgetNodes();
  const [login, setLogin] = useState(user?.login ?? "");
  const [role, setRole] = useState<"admin" | "viewer">(user?.role ?? "viewer");
  const [subtree, setSubtree] = useState(user?.subtree ?? "");
  const [enabled, setEnabled] = useState(user?.enabled ?? true);
  const [password, setPassword] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.saveUser({ login: login.trim(), password: password || null, role, subtree: subtree || null, enabled, version: user ? user.version : 0, reason: reason.trim() });
      toast.success(user ? "User updated" : "User added");
      void client.invalidateQueries({ queryKey: keys.users(org) });
      onClose();
    } catch (e) {
      setError(isApiError(e) && e.kind === "conflict" ? "This user changed since you opened it. Reopen to edit the current version." : describeError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={user ? `Edit ${user.login}` : "Add user"} description={user ? `Version ${user.version}` : "The user signs in with the organization ID, this login and the initial password."}>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Field label="Login" htmlFor="u-l" className="sm:col-span-2"><Input id="u-l" value={login} disabled={Boolean(user)} onChange={(e) => setLogin(e.target.value)} autoComplete="off" /></Field>
        <Field label="Role" htmlFor="u-r"><select id="u-r" value={role} onChange={(e) => setRole(e.target.value as "admin" | "viewer")} className="h-8 rounded-md border border-line bg-inset px-2 text-sm"><option value="viewer">Viewer</option><option value="admin">Administrator</option></select></Field>
        <Field label="Budget subtree" htmlFor="u-s"><select id="u-s" value={subtree} onChange={(e) => setSubtree(e.target.value)} className="h-8 rounded-md border border-line bg-inset px-2 text-sm"><option value="">Whole organization</option>{nodes.map((n) => <option key={n.node_id} value={n.node_id}>{n.name}</option>)}</select></Field>
        <Field label={user ? "New password (optional)" : "Initial password"} htmlFor="u-p" className="sm:col-span-2" hint="At least 14 characters"><Input id="u-p" type="password" autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} /></Field>
        <label className="flex items-center gap-2 text-xs sm:col-span-2"><input type="checkbox" className="accent-[var(--accent)]" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />Enabled (disabling signs out all of the user's sessions)</label>
        <Field label="Reason" htmlFor="u-why" className="sm:col-span-2"><Input id="u-why" value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
        {user ? <p className="text-[11px] text-fg-4 sm:col-span-2">Changes are recorded in the audit log with your login and reason.</p> : null}
        {error ? <p role="alert" className="text-xs text-danger sm:col-span-2">{error}</p> : null}
        <div className="flex justify-end gap-2 sm:col-span-2"><Button variant="ghost" onClick={onClose}>Cancel</Button><Button variant="primary" loading={busy} disabled={!login.trim() || reason.trim().length < 3 || (!user && password.length < 14) || (password.length > 0 && password.length < 14)} onClick={() => void save()}>Save</Button></div>
      </div>
    </Modal>
  );
}
