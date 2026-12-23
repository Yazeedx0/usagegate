import { Tx, useTx } from "@/i18n";
import { Slot } from "radix-ui";
import { forwardRef, type ButtonHTMLAttributes, type InputHTMLAttributes, type ReactNode, type TextareaHTMLAttributes } from "react";
import { Loader2 } from "lucide-react";
import { cn } from "@/lib/cn";

type Variant = "primary" | "secondary" | "ghost" | "danger" | "outline";
type Size = "xs" | "sm" | "md";

const variants: Record<Variant, string> = {
  primary: "bg-accent text-accent-fg hover:brightness-110 active:brightness-95 font-[560]",
  secondary: "bg-bg-3 text-fg-1 hover:bg-line border border-line",
  outline: "border border-line-strong text-fg-1 hover:bg-bg-3",
  ghost: "text-fg-2 hover:text-fg-1 hover:bg-bg-3",
  danger: "bg-danger text-on-danger hover:brightness-110 font-[560]",
};
const sizes: Record<Size, string> = {
  xs: "h-6 px-2 text-xs gap-1 rounded-sm",
  sm: "h-7 px-2.5 text-sm gap-1.5 rounded-md",
  md: "h-[var(--control-height)] px-3 text-sm gap-2 rounded-md",
};

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  loading?: boolean;
  asChild?: boolean;
  icon?: ReactNode;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = "secondary", size = "md", loading, asChild, icon, className, children, disabled, ...rest },
  ref,
) {
  const Comp = asChild ? Slot.Root : "button";
  return (
    <Comp
      ref={ref}
      className={cn(
        "inline-flex select-none items-center justify-center whitespace-nowrap transition-[background,color,filter] duration-150 disabled:pointer-events-none disabled:opacity-45",
        variants[variant],
        sizes[size],
        className,
      )}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      {...rest}
    >
      {asChild ? children : (
        <>
          {loading ? <Loader2 className="size-3.5 animate-spin" aria-hidden /> : icon}
          <Tx>{children}</Tx>
        </>
      )}
    </Comp>
  );
});

export const IconButton = forwardRef<HTMLButtonElement, ButtonProps & { label: string }>(function IconButton(
  { label, size = "sm", className, children, variant = "ghost", ...rest },
  ref,
) {
  const tx = useTx();
  return (
    <Button
      ref={ref}
      variant={variant}
      size={size}
      aria-label={tx(label)}
      title={tx(label)}
      className={cn(size === "xs" ? "w-6 px-0!" : size === "sm" ? "w-7 px-0!" : "w-8 px-0!", className)}
      {...rest}
    >
      {children}
    </Button>
  );
});

export function Kbd({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <kbd className={cn("inline-flex h-[18px] min-w-[18px] items-center justify-center rounded-[4px] border border-line bg-bg-2 px-1 font-mono text-[10.5px] text-fg-3", className)}>
      {children}
    </kbd>
  );
}

export function Skeleton({ className }: { className?: string }) {
  return <div className={cn("skeleton", className)} aria-hidden />;
}

export function Spinner({ className }: { className?: string }) {
  return <Loader2 className={cn("size-4 animate-spin text-fg-3", className)} aria-label="Loading" />;
}

export const Input = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement> & { invalid?: boolean; leading?: ReactNode }>(
  function Input({ className, invalid, leading, ...rest }, ref) {
    const input = (
      <input
        ref={ref}
        aria-invalid={invalid || undefined}
        className={cn(
          "h-8 w-full rounded-md border border-line bg-inset px-2.5 text-sm text-fg-1 placeholder:text-fg-4 outline-none transition-colors",
          "hover:border-line-strong focus:border-accent-line focus:ring-2 focus:ring-accent/20",
          invalid && "border-danger/70 focus:border-danger focus:ring-danger/20",
          leading ? "ps-8" : "",
          className,
        )}
        {...rest}
      />
    );
    if (!leading) return input;
    return (
      <div className="relative">
        <span className="pointer-events-none absolute inset-y-0 start-2.5 flex items-center text-fg-3">{leading}</span>
        {input}
      </div>
    );
  },
);

export const Textarea = forwardRef<HTMLTextAreaElement, TextareaHTMLAttributes<HTMLTextAreaElement> & { invalid?: boolean }>(
  function Textarea({ className, invalid, ...rest }, ref) {
    return (
      <textarea
        ref={ref}
        aria-invalid={invalid || undefined}
        className={cn(
          "min-h-16 w-full rounded-md border border-line bg-inset px-2.5 py-2 text-sm text-fg-1 placeholder:text-fg-4 outline-none",
          "hover:border-line-strong focus:border-accent-line focus:ring-2 focus:ring-accent/20",
          invalid && "border-danger/70",
          className,
        )}
        {...rest}
      />
    );
  },
);

export function Field({ label, hint, error, children, htmlFor, className }: { label: string; hint?: ReactNode; error?: string; children: ReactNode; htmlFor?: string; className?: string }) {
  return (
    <div className={cn("flex flex-col gap-1.5", className)}>
      <label htmlFor={htmlFor} className="text-xs font-[550] text-fg-2"><Tx>{label}</Tx></label>
      {children}
      {error ? <p className="text-xs text-danger" role="alert">{error}</p> : hint ? <p className="text-xs text-fg-3"><Tx>{hint}</Tx></p> : null}
    </div>
  );
}

export function Divider({ className, vertical }: { className?: string; vertical?: boolean }) {
  return <div role="separator" className={cn(vertical ? "w-px self-stretch bg-line" : "h-px w-full bg-line", className)} />;
}

export function Segmented<T extends string>({ value, onChange, options, size = "sm", label }: { value: T; onChange: (v: T) => void; options: { value: T; label: ReactNode; title?: string }[]; size?: "xs" | "sm"; label: string }) {
  const tx = useTx();
  return (
    <div role="radiogroup" aria-label={tx(label)} className="inline-flex max-w-full items-center overflow-x-auto rounded-md border border-line bg-inset p-0.5">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={value === o.value}
          title={o.title}
          onClick={() => onChange(o.value)}
          className={cn(
            "shrink-0 whitespace-nowrap rounded-[5px] font-[520] transition-colors",
            size === "xs" ? "h-5 px-1.5 text-2xs" : "h-6 px-2 text-xs",
            value === o.value ? "bg-bg-1 text-fg-1 shadow-[0_0_0_1px_var(--line-strong)]" : "text-fg-3 hover:text-fg-1",
          )}
        >
          <Tx>{o.label}</Tx>
        </button>
      ))}
    </div>
  );
}
