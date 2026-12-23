import { AlertTriangle, ArrowLeft, RotateCcw } from "lucide-react";
import { isRouteErrorResponse, useNavigate, useRouteError } from "react-router";
import { Button } from "@/design/primitives";

export function RouteError() {
  const error = useRouteError();
  const navigate = useNavigate();
  const status = isRouteErrorResponse(error) ? error.status : null;
  const title = status === 403 ? "You do not have access to this workspace" : status === 404 ? "This page could not be found" : "This workspace could not be loaded";
  const detail = status === 403 ? "Your current role or project scope does not permit this operation." : status === 404 ? "The link may be outdated, or the resource may have been removed." : "Your financial data has not been changed. Reload the route or return to the overview; contact the operator if the problem continues.";
  return (
    <main className="flex min-h-dvh items-center justify-center bg-bg-0 p-6" aria-labelledby="route-error-title">
      <section className="w-full max-w-lg rounded-lg border border-line bg-bg-1 p-6 shadow-panel">
        <span className="mb-4 flex size-9 items-center justify-center rounded-md bg-danger-soft text-danger"><AlertTriangle className="size-4" /></span>
        <p className="eyebrow">Route recovery{status ? ` · ${status}` : ""}</p>
        <h1 id="route-error-title" className="mt-1 text-xl font-[620] tracking-[-0.02em]">{title}</h1>
        <p className="mt-2 text-sm leading-6 text-fg-2">{detail}</p>
        <div className="mt-5 flex flex-wrap gap-2">
          <Button variant="primary" icon={<RotateCcw className="size-3.5" />} onClick={() => window.location.reload()}>Reload route</Button>
          <Button variant="outline" icon={<ArrowLeft className="size-3.5 rtl:rotate-180" />} onClick={() => navigate("/")}>Return to overview</Button>
        </div>
      </section>
    </main>
  );
}
