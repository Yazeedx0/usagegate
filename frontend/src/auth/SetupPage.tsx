import { ArrowLeft, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router";
import { useApi } from "@/api/context";
import { describeError } from "@/api/errors";
import { Wordmark } from "@/design/Logo";
import { Button, Field, Input } from "@/design/primitives";

export function SetupPage() {
  const api = useApi();
  const [result, setResult] = useState<"idle" | "done">("idle");
  const [password, setPassword] = useState("");
  const [login, setLogin] = useState("");
  const [org, setOrg] = useState("");
  const [orgName, setOrgName] = useState("");
  const [bootstrapToken, setBootstrapToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.setupAdministrator({ organization: org.trim(), organizationName: orgName.trim() || undefined, login: login.trim(), password, bootstrapToken: bootstrapToken.trim() });
      setResult("done");
    } catch (e) {
      setError(describeError(e));
    } finally {
      setBusy(false);
    }
  };
  const valid = org.trim().length > 0 && login.trim().length > 0 && password.length >= 14 && bootstrapToken.trim().length >= 32;
  return (
    <div className="flex min-h-dvh items-center justify-center bg-bg-0 px-5 py-10">
      <div className="w-full max-w-[440px]">
        <Wordmark />
        <h1 className="mt-8 text-xl font-[620] tracking-[-0.02em]">Initial administrator</h1>
        <p className="mt-1 text-sm text-fg-3">Create the first console administrator using the operator bootstrap token.</p>
        {result === "done" ? (
          <div className="mt-6 rounded-lg border border-ok/30 bg-ok-soft p-4 text-sm text-ok">
            Administrator created. You can <Link to="/login" className="underline">sign in now</Link>.
          </div>
        ) : (
          <form className="mt-6 flex flex-col gap-4" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
            <Field label="Bootstrap token" htmlFor="s-token" hint="Configured by the operator as USAGEGATE_BOOTSTRAP_TOKEN (at least 32 characters). Shown once; remove it after setup.">
              <Input id="s-token" type="password" value={bootstrapToken} onChange={(e) => setBootstrapToken(e.target.value)} autoComplete="off" leading={<ShieldCheck className="size-3.5" />} />
            </Field>
            <Field label="Organization ID" htmlFor="s-org"><Input id="s-org" value={org} onChange={(e) => setOrg(e.target.value)} className="num text-xs" placeholder="00000000-0000-0000-0000-000000000000" /></Field>
            <Field label="Organization name (new organizations)" htmlFor="s-org-name" hint="Optional when the organization already exists."><Input id="s-org-name" value={orgName} onChange={(e) => setOrgName(e.target.value)} maxLength={256} /></Field>
            <Field label="Administrator login" htmlFor="s-login"><Input id="s-login" value={login} onChange={(e) => setLogin(e.target.value)} autoComplete="username" /></Field>
            <Field label="Password" htmlFor="s-pw" hint="At least 14 characters (server policy)." error={password && password.length < 14 ? "Use at least 14 characters" : undefined}>
              <Input id="s-pw" type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="new-password" />
            </Field>
            {error ? <p role="alert" className="rounded-md border border-danger/30 bg-danger-soft px-3 py-2 text-sm text-danger">{error}</p> : null}
            <Button type="submit" variant="primary" loading={busy} disabled={!valid}>Create administrator</Button>
          </form>
        )}
        <Link to="/login" className="mt-6 inline-flex items-center gap-1 text-xs text-fg-3 hover:text-fg-1"><ArrowLeft className="size-3.5" />Back to sign in</Link>
      </div>
    </div>
  );
}
