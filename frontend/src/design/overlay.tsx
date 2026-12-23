import { Tx } from "@/i18n";
import { Dialog as D, DropdownMenu as DM, Popover as P, Tooltip as TT } from "radix-ui";
import { X } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/cn";
import { IconButton } from "./primitives";

export function Tip({ content, children, side = "top" }: { content: ReactNode; children: ReactNode; side?: "top" | "bottom" | "left" | "right" }) {
  if (!content) return <>{children}</>;
  return (
    <TT.Root delayDuration={250}>
      <TT.Trigger asChild>{children}</TT.Trigger>
      <TT.Portal>
        <TT.Content
          side={side}
          sideOffset={6}
          collisionPadding={8}
          className="z-[80] max-w-xs rounded-md border border-line-strong bg-bg-1 px-2 py-1 text-xs text-fg-1 shadow-pop data-[state=delayed-open]:animate-in"
        >
          {content}
        </TT.Content>
      </TT.Portal>
    </TT.Root>
  );
}

export const TooltipProvider = TT.Provider;

export function Modal({
  open,
  onOpenChange,
  title,
  description,
  children,
  footer,
  width = "max-w-lg",
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
  width?: string;
}) {
  return (
    <D.Root open={open} onOpenChange={onOpenChange}>
      <D.Portal>
        <D.Overlay className="fixed inset-0 z-[60] bg-[var(--scrim)] backdrop-blur-[1px] data-[state=open]:animate-[fade_120ms_ease-out]" />
        <D.Content
          className={cn(
            "fixed left-1/2 top-[12vh] z-[61] flex max-h-[80vh] w-[calc(100vw-24px)] -translate-x-1/2 flex-col overflow-hidden rounded-lg border border-line-strong bg-bg-1 shadow-pop outline-none",
            "data-[state=open]:animate-[pop_160ms_var(--ease-out-quint)]",
            width,
          )}
        >
          <div className="flex items-start justify-between gap-4 border-b border-line px-5 py-4">
            <div className="min-w-0">
              <D.Title className="text-base font-[600] text-fg-1"><Tx>{title}</Tx></D.Title>
              {description ? <D.Description className="mt-0.5 text-sm text-fg-3"><Tx>{description}</Tx></D.Description> : <D.Description className="sr-only">{title}</D.Description>}
            </div>
            <D.Close asChild>
              <IconButton label="Close" size="sm"><X className="size-4" /></IconButton>
            </D.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">{children}</div>
          {footer ? <div className="flex items-center justify-end gap-2 border-t border-line bg-bg-2 px-5 py-3">{footer}</div> : null}
        </D.Content>
      </D.Portal>
    </D.Root>
  );
}

/** Right-side panel for investigation details. Non-modal on wide screens would trap context; keep it modal for focus safety. */
export function Sheet({
  open,
  onOpenChange,
  title,
  subtitle,
  children,
  actions,
  width = "w-[min(720px,100vw)]",
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  subtitle?: ReactNode;
  children: ReactNode;
  actions?: ReactNode;
  width?: string;
}) {
  return (
    <D.Root open={open} onOpenChange={onOpenChange}>
      <D.Portal>
        <D.Overlay className="fixed inset-0 z-[60] bg-[var(--scrim)] data-[state=open]:animate-[fade_120ms_ease-out]" />
        <D.Content
          className={cn(
            "fixed inset-y-0 end-0 z-[61] flex flex-col border-s border-line-strong bg-bg-1 shadow-pop outline-none",
            "data-[state=open]:animate-[slide-in_220ms_var(--ease-out-quint)]",
            width,
          )}
        >
          <div className="flex items-start justify-between gap-3 border-b border-line px-5 py-3.5">
            <div className="min-w-0">
              <D.Title className="truncate text-base font-[600] text-fg-1">{title}</D.Title>
              {subtitle ? <D.Description asChild><div className="mt-0.5 text-xs text-fg-3">{subtitle}</div></D.Description> : <D.Description className="sr-only">Details</D.Description>}
            </div>
            <div className="flex shrink-0 items-center gap-1">
              {actions}
              <D.Close asChild>
                <IconButton label="Close panel" size="sm"><X className="size-4" /></IconButton>
              </D.Close>
            </div>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto">{children}</div>
        </D.Content>
      </D.Portal>
    </D.Root>
  );
}

export const Menu = DM.Root;
export const MenuTrigger = DM.Trigger;
export function MenuContent({ children, align = "end", className }: { children: ReactNode; align?: "start" | "end" | "center"; className?: string }) {
  return (
    <DM.Portal>
      <DM.Content
        align={align}
        sideOffset={6}
        collisionPadding={8}
        className={cn("z-[70] min-w-48 rounded-lg border border-line-strong bg-bg-1 p-1 shadow-pop data-[state=open]:animate-[pop_120ms_var(--ease-out-quint)]", className)}
      >
        {children}
      </DM.Content>
    </DM.Portal>
  );
}
export function MenuItem({ children, onSelect, icon, shortcut, danger, disabled }: { children: ReactNode; onSelect?: () => void; icon?: ReactNode; shortcut?: ReactNode; danger?: boolean; disabled?: boolean }) {
  return (
    <DM.Item
      onSelect={onSelect}
      disabled={disabled}
      className={cn(
        "flex h-8 cursor-default select-none items-center gap-2.5 rounded-md px-2 text-sm outline-none data-[disabled]:opacity-40",
        danger ? "text-danger data-[highlighted]:bg-danger-soft" : "text-fg-1 data-[highlighted]:bg-bg-3",
      )}
    >
      {icon ? <span className="text-fg-3 [&_svg]:size-4">{icon}</span> : null}
      <span className="flex-1">{children}</span>
      {shortcut ? <span className="text-xs text-fg-4">{shortcut}</span> : null}
    </DM.Item>
  );
}
export function MenuLabel({ children }: { children: ReactNode }) {
  return <DM.Label className="px-2 pb-1 pt-2 eyebrow">{children}</DM.Label>;
}
export function MenuSeparator() {
  return <DM.Separator className="my-1 h-px bg-line" />;
}
export const MenuRadioGroup = DM.RadioGroup;
export function MenuRadioItem({ value, children }: { value: string; children: ReactNode }) {
  return (
    <DM.RadioItem value={value} className="flex h-8 cursor-default items-center gap-2 rounded-md px-2 text-sm text-fg-1 outline-none data-[highlighted]:bg-bg-3">
      <span className="flex size-4 items-center justify-center">
        <DM.ItemIndicator><span className="block size-1.5 rounded-full bg-accent" /></DM.ItemIndicator>
      </span>
      {children}
    </DM.RadioItem>
  );
}

export const Popover = P.Root;
export const PopoverTrigger = P.Trigger;
export function PopoverContent({ children, className, align = "start" }: { children: ReactNode; className?: string; align?: "start" | "end" | "center" }) {
  return (
    <P.Portal>
      <P.Content
        align={align}
        sideOffset={6}
        collisionPadding={8}
        className={cn("z-[70] rounded-lg border border-line-strong bg-bg-1 shadow-pop outline-none data-[state=open]:animate-[pop_120ms_var(--ease-out-quint)]", className)}
      >
        {children}
      </P.Content>
    </P.Portal>
  );
}
