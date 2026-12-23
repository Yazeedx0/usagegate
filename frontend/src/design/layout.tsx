import { Tx } from "@/i18n";
import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

export function PageHeader({ title, description, actions, meta, className }: { title: ReactNode; description?: ReactNode; actions?: ReactNode; meta?: ReactNode; className?: string }) {
  return (
    <div className={cn("flex flex-col gap-3 pb-5 md:flex-row md:items-end md:justify-between", className)}>
      <div className="min-w-0">
        <h1 className="text-[22px] font-[620] leading-7 tracking-[-0.025em] text-fg-1"><Tx>{title}</Tx></h1>
        {description ? <p className="mt-1 max-w-2xl text-sm text-fg-3"><Tx>{description}</Tx></p> : null}
        {meta ? <div className="mt-2 flex flex-wrap items-center gap-2">{meta}</div> : null}
      </div>
      {actions ? <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div> : null}
    </div>
  );
}

/** A bordered region. Panels group related information; they are not decoration. */
export function Panel({
  title,
  description,
  actions,
  children,
  className,
  bodyClassName,
  footer,
  id,
}: {
  title?: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
  bodyClassName?: string;
  footer?: ReactNode;
  id?: string;
}) {
  return (
    <section id={id} className={cn("flex min-w-0 flex-col rounded-lg border border-line bg-bg-1 shadow-panel", className)}>
      {title || actions ? (
        <header className="flex min-h-11 items-center justify-between gap-3 border-b border-line px-4 py-2">
          <div className="min-w-0">
            {title ? <h2 className="text-sm font-[600] text-fg-1"><Tx>{title}</Tx></h2> : null}
            {description ? <p className="break-words text-xs text-fg-3"><Tx>{description}</Tx></p> : null}
          </div>
          {actions ? <div className="flex shrink-0 items-center gap-1.5">{actions}</div> : null}
        </header>
      ) : null}
      <div className={cn("min-h-0 flex-1", bodyClassName)}>{children}</div>
      {footer ? <footer className="border-t border-line px-4 py-2 text-xs text-fg-3">{footer}</footer> : null}
    </section>
  );
}

export function Page({ children, className, wide }: { children: ReactNode; className?: string; wide?: boolean }) {
  return <div className={cn("mx-auto w-full px-4 pb-16 pt-5 sm:px-6 lg:px-8", wide ? "max-w-[1760px]" : "max-w-[1480px]", className)}>{children}</div>;
}

export function SectionLabel({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn("eyebrow mb-2", className)}>{children}</div>;
}
