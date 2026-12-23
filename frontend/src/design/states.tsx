import { Tx } from "@/i18n";
import { CircleSlash, LockKeyhole, PlugZap, RefreshCw, SearchX, WifiOff } from "lucide-react";
import type { ReactNode } from "react";
import { ApiError, UnsupportedError, describeError } from "@/api/errors";
import { cn } from "@/lib/cn";
import { Button } from "./primitives";

function Frame({ icon, title, children, action, className, compact }: { icon: ReactNode; title: ReactNode; children?: ReactNode; action?: ReactNode; className?: string; compact?: boolean }) {
  return (
    <div className={cn("flex flex-col items-center justify-center text-center", compact ? "gap-1.5 px-4 py-6" : "gap-2 px-6 py-12", className)}>
      <div className="flex size-8 items-center justify-center rounded-md border border-line bg-bg-2 text-fg-3 [&_svg]:size-4">{icon}</div>
      <div className="text-sm font-[560] text-fg-1"><Tx>{title}</Tx></div>
      {children ? <div className="max-w-md text-xs leading-5 text-fg-3"><Tx>{children}</Tx></div> : null}
      {action ? <div className="mt-1">{action}</div> : null}
    </div>
  );
}

export function EmptyState({ title, children, action, icon, className, compact }: { title: ReactNode; children?: ReactNode; action?: ReactNode; icon?: ReactNode; className?: string; compact?: boolean }) {
  return <Frame icon={icon ?? <SearchX />} title={title} action={action} className={className} compact={compact}>{children}</Frame>;
}

export function UnsupportedState({ title = "Not available from this server", children, gap, className, compact }: { title?: ReactNode; children?: ReactNode; gap?: string; className?: string; compact?: boolean }) {
  return (
    <Frame icon={<PlugZap />} title={title} className={className} compact={compact}>
      {children}
      {gap ? <div className="mt-1.5 font-mono text-[10.5px] text-fg-4">API gap {gap}</div> : null}
    </Frame>
  );
}

/** Renders any query error with the right semantics: unsupported, forbidden, offline or failure. */
export function ErrorState({ error, retry, className, compact }: { error: unknown; retry?: () => void; className?: string; compact?: boolean }) {
  if (error instanceof UnsupportedError) return <UnsupportedState gap={error.gap} className={className} compact={compact}>{error.message}</UnsupportedState>;
  if (error instanceof ApiError && error.kind === "forbidden") {
    return <Frame icon={<LockKeyhole />} title="You don't have access to this" className={className} compact={compact}>{error.message}. Ask an organization administrator for access.</Frame>;
  }
  if (error instanceof ApiError && error.kind === "network") {
    return <Frame icon={<WifiOff />} title="Server unreachable" className={className} compact={compact} action={retry ? <Button size="sm" onClick={retry} icon={<RefreshCw className="size-3.5" />}>Retry</Button> : null}>No data is shown rather than stale or estimated values.</Frame>;
  }
  return (
    <Frame icon={<CircleSlash />} title="Couldn't load this" className={className} compact={compact} action={retry ? <Button size="sm" onClick={retry} icon={<RefreshCw className="size-3.5" />}>Retry</Button> : null}>
      {describeError(error)}
    </Frame>
  );
}
