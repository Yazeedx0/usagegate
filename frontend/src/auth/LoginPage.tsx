import { zodResolver } from "@hookform/resolvers/zod";
import { AlertTriangle, ArrowRight, Building2, Lock, ShieldCheck } from "lucide-react";
import { useEffect } from "react";
import { useForm } from "react-hook-form";
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from "react-router";
import { z } from "zod";
import { useApi } from "@/api/context";
import { describeError, isApiError } from "@/api/errors";
import { Wordmark } from "@/design/Logo";
import { Button, Field, Input } from "@/design/primitives";
import { Badge } from "@/design/status";
import { useUi } from "@/state/ui";
import { useSession } from "./session";

const schema = z.object({
  organization: z.uuid({ error: "Enter the organization ID (a UUID) from your administrator" }),
  login: z.string().trim().min(1, "Enter your login").max(128),
  password: z.string().min(1, "Enter your password").max(512),
  remember: z.boolean(),
});
type Values = z.infer<typeof schema>;

export function LoginPage() {
  const { status, signIn, unreachable, recheck } = useSession();
  const api = useApi();
  const navigate = useNavigate();
  const location = useLocation();
  const [params] = useSearchParams();
  const remembered = useUi((s) => s.rememberedOrgs);
  const rememberOrg = useUi((s) => s.rememberOrg);
  const from = (location.state as { from?: string } | null)?.from ?? "/";
  // Compile-time flag so production bundles contain no demo credentials.
  const demo = __DEMO__ && api.mode === "demo";

  const form = useForm<Values>({
    resolver: zodResolver(schema),
    defaultValues: {
      organization: params.get("org") ?? remembered[0]?.id ?? (demo ? "5f1c2a90-7d3e-4b8a-9c11-2e6f0b4d8a21" : ""),
      login: demo ? "ops@northwind.example" : "",
      password: demo ? "demo-password" : "",
      remember: remembered.length > 0,
    },
  });

  useEffect(() => {
    if (params.get("org")) form.setValue("organization", params.get("org")!);
  }, [params, form]);

  if (status === "authenticated") return <Navigate to={from} replace />;

  const onSubmit = form.handleSubmit(async (values) => {
    try {
      await signIn({ organization: values.organization, login: values.login, password: values.password });
      if (values.remember) {
        const orgs = await api.records("organizations", { limit: 1 }).catch(() => null);
        rememberOrg({ id: values.organization, name: orgs?.items[0]?.name ?? values.organization.slice(0, 8) });
      }
      navigate(from, { replace: true });
    } catch (error) {
      form.setError("root", {
        message: isApiError(error) && error.kind === "unauthenticated" ? "The organization, login or password is not correct." : describeError(error),
      });
    }
  });

  const errors = form.formState.errors;
  return (
    <div className="grid min-h-dvh bg-bg-0 lg:grid-cols-[1fr_minmax(440px,520px)]">
      <aside className="relative hidden overflow-hidden border-e border-line lg:flex lg:flex-col lg:justify-between lg:p-12">
        <Wordmark />
        <div className="max-w-md">
          <h1 className="text-[34px] font-[620] leading-[1.1] tracking-[-0.035em] text-fg-1">Control AI spending without a gateway.</h1>
          <p className="mt-4 text-[15px] leading-6 text-fg-2">Admission decisions, exact accounting and provider reconciliation for every model call. Requests go straight to the provider; UsageGate keeps the books.</p>
          <ul className="mt-8 space-y-3 text-sm text-fg-2">
            {[
              ["Integer nano-USD accounting", "No floating point anywhere between the provider and your ledger."],
              ["Uncertain is never zero", "Unknown outcomes stay visible as exposure until evidence resolves them."],
              ["Self-hosted", "Your data stays on your infrastructure. No external telemetry."],
            ].map(([t, d]) => (
              <li key={t} className="flex gap-3">
                <ShieldCheck className="mt-0.5 size-4 shrink-0 text-accent" />
                <span><span className="font-[560] text-fg-1">{t}.</span> {d}</span>
              </li>
            ))}
          </ul>
        </div>
        <p className="text-xs text-fg-4">Apache-2.0 · Self-hosted console</p>
      </aside>

      <main className="flex items-center justify-center px-5 py-10">
        <div className="w-full max-w-[380px]">
          <div className="mb-8 lg:hidden"><Wordmark /></div>
          <h2 className="text-xl font-[620] tracking-[-0.02em]">Sign in</h2>
          <p className="mt-1 text-sm text-fg-3">Console sessions are scoped to one organization.</p>
          {demo ? <div className="mt-4"><Badge tone="provisional">Demo build · any password of 4+ characters</Badge></div> : null}
          {params.get("expired") ? (
            <div role="status" className="mt-4 flex gap-2 rounded-md border border-warn/30 bg-warn-soft px-3 py-2 text-sm text-warn">
              <AlertTriangle className="mt-0.5 size-4 shrink-0" />Your session ended. Sign in again to continue.
            </div>
          ) : null}
          {unreachable ? (
            <div role="alert" className="mt-4 flex items-start gap-2 rounded-md border border-danger/30 bg-danger-soft px-3 py-2 text-sm text-danger">
              <AlertTriangle className="mt-0.5 size-4" />
              <span className="flex-1">The UsageGate server is not responding. Signing in will not work until it is back.</span>
              <button type="button" onClick={recheck} className="font-[560] underline underline-offset-2">Retry</button>
            </div>
          ) : null}
          <form className="mt-6 flex flex-col gap-4" onSubmit={onSubmit} noValidate>
            <Field label="Organization ID" htmlFor="organization" error={errors.organization?.message} hint={remembered.length ? undefined : "Ask an administrator for your organization's UUID."}>
              <Input id="organization" autoComplete="organization" leading={<Building2 className="size-3.5" />} placeholder="00000000-0000-0000-0000-000000000000" className="font-mono text-xs" invalid={!!errors.organization} {...form.register("organization")} />
            </Field>
            {remembered.length ? (
              <div className="-mt-2 flex flex-wrap gap-1.5">
                {remembered.map((o) => (
                  <button key={o.id} type="button" onClick={() => form.setValue("organization", o.id, { shouldValidate: true })} className="rounded-md border border-line px-2 py-0.5 text-xs text-fg-2 hover:border-line-strong hover:text-fg-1">
                    {o.name}
                  </button>
                ))}
              </div>
            ) : null}
            <Field label="Login" htmlFor="login" error={errors.login?.message}>
              <Input id="login" autoComplete="username" invalid={!!errors.login} {...form.register("login")} />
            </Field>
            <Field label="Password" htmlFor="password" error={errors.password?.message}>
              <Input id="password" type="password" autoComplete="current-password" leading={<Lock className="size-3.5" />} invalid={!!errors.password} {...form.register("password")} />
            </Field>
            <label className="flex items-center gap-2 text-xs text-fg-2">
              <input type="checkbox" className="accent-[var(--accent)]" {...form.register("remember")} />
              Remember this organization on this device (ID and name only)
            </label>
            {errors.root ? <p role="alert" className="rounded-md border border-danger/30 bg-danger-soft px-3 py-2 text-sm text-danger">{errors.root.message}</p> : null}
            <Button type="submit" variant="primary" size="md" loading={form.formState.isSubmitting} className="mt-1 h-9">
              Sign in <ArrowRight className="size-4" />
            </Button>
          </form>
          <p className="mt-6 text-xs text-fg-3">
            First deployment? <Link to="/setup" className="text-accent hover:underline">Initial administrator setup</Link>
          </p>
        </div>
      </main>
    </div>
  );
}
