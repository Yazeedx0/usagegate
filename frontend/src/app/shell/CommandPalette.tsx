import { useT } from "@/i18n";
import { Command } from "cmdk";
import { Building2, CalendarRange, FlaskConical, Hash, ListTree, Loader2, Moon, Palette, PanelLeft, Sparkles, Sun, Wallet } from "lucide-react";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { Dialog } from "radix-ui";
import { useResourceSearch } from "@/api/queries";
import { useSession } from "@/auth/session";
import { Kbd } from "@/design/primitives";
import { PRESETS, resolvePreset } from "@/lib/time";
import { useUi } from "@/state/ui";
import { ALL_NAV } from "../nav";

export function CommandPalette() {
  const t = useT();
  const open = useUi((s) => s.paletteOpen);
  const setOpen = useUi((s) => s.setPaletteOpen);
  const navigate = useNavigate();
  const { isAdmin } = useSession();
  const [query, setQuery] = useState("");
  const [debounced, setDebounced] = useState("");
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(query.trim()), 220);
    return () => window.clearTimeout(timer);
  }, [query]);
  const resources = useResourceSearch(debounced, open);
  const ui = useUi.getState;
  const run = (fn: () => void) => {
    setOpen(false);
    setQuery("");
    fn();
  };
  const trimmed = query.trim();
  return (
    <Dialog.Root open={open} onOpenChange={setOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-[90] bg-[var(--scrim)] data-[state=open]:animate-[fade_100ms_ease-out]" />
        <Dialog.Content className="fixed left-1/2 top-[14vh] z-[91] w-[min(640px,calc(100vw-24px))] -translate-x-1/2 overflow-hidden rounded-xl border border-line-strong bg-bg-1 shadow-pop data-[state=open]:animate-[pop_140ms_var(--ease-out-quint)]">
          <Dialog.Title className="sr-only">{t("Command palette")}</Dialog.Title>
          <Dialog.Description className="sr-only">Search pages and actions</Dialog.Description>
          <Command label={t("Command palette")} loop className="[&_[cmdk-group-heading]]:eyebrow [&_[cmdk-group-heading]]:px-3 [&_[cmdk-group-heading]]:pb-1 [&_[cmdk-group-heading]]:pt-3">
            <div className="flex items-center gap-2 border-b border-line px-3">
              <Hash className="size-4 text-fg-4" />
              <Command.Input value={query} onValueChange={setQuery} placeholder={t("Search pages, actions, or paste a request ID…")} className="h-12 flex-1 bg-transparent text-[15px] text-fg-1 placeholder:text-fg-4 outline-none" />
              <Kbd>Esc</Kbd>
            </div>
            <Command.List className="max-h-[56vh] overflow-y-auto p-1.5">
              <Command.Empty className="px-3 py-8 text-center text-sm text-fg-3">{t("No results.")}</Command.Empty>
              {trimmed.length >= 2 ? (
                <Command.Group heading="Organization resources">
                  {resources.isFetching ? <div className="flex h-9 items-center gap-2 px-2.5 text-xs text-fg-3"><Loader2 className="size-3.5 animate-spin" />Searching the server…</div> : null}
                  {resources.isError ? <div className="px-2.5 py-2 text-xs text-danger">{resources.error.message}</div> : null}
                  {resources.data?.map((result) => {
                    const path = result.kind === "request" ? `/requests?id=${result.identifier}` : result.kind === "customer" ? `/customers?name=${encodeURIComponent(result.identifier)}` : `/budgets?node=${result.identifier}`;
                    const Icon = result.kind === "request" ? ListTree : result.kind === "customer" ? Building2 : Wallet;
                    return <Item key={`${result.kind}:${result.identifier}`} value={`${result.kind} ${result.label} ${result.identifier}`} onSelect={() => run(() => navigate(path))} icon={<Icon />}><span className="truncate">{result.label}<span className="ms-2 text-xs text-fg-3">{result.detail}</span></span></Item>;
                  })}
                  {!resources.isFetching && !resources.isError && resources.data?.length === 0 ? <div className="px-2.5 py-2 text-xs text-fg-3">No matching requests, customers, or budgets.</div> : null}
                </Command.Group>
              ) : null}
              {trimmed.length > 6 ? (
                <Command.Group heading="Agent">
                  <Item value={`ask ${trimmed}`} onSelect={() => run(() => ui().askAgent(trimmed))} icon={<Sparkles />}>Ask the agent: “{trimmed}”</Item>
                </Command.Group>
              ) : null}
              <Command.Group heading={t("Go to")}>
                {ALL_NAV.filter((n) => !n.adminOnly || isAdmin).map((n) => (
                  <Item key={n.path} value={`${n.label} ${t(n.label)} ${n.keywords ?? ""}`} onSelect={() => run(() => navigate(n.path))} icon={<n.icon />} hint={n.shortcut}>
                    {t(n.label)}
                  </Item>
                ))}
              </Command.Group>
              <Command.Group heading={t("Date range")}>
                {PRESETS.map((p) => (
                  <Item key={p.value} value={`range ${p.label}`} onSelect={() => run(() => ui().setRange(resolvePreset(p.value)))} icon={<CalendarRange />}>Set range: {p.label}</Item>
                ))}
              </Command.Group>
              <Command.Group heading={t("Preferences")}>
                <Item value="design preview toggle finance direction" onSelect={() => run(() => ui().setDesignPreview(!ui().designPreview))} icon={<Palette />}>{t("Toggle design preview")}</Item>
                <Item value="design lab compare directions" onSelect={() => run(() => navigate("/design-lab"))} icon={<FlaskConical />}>{t("Open the Design Lab")}</Item>
                <Item value="theme dark" onSelect={() => run(() => ui().setTheme("dark"))} icon={<Moon />}>{t("Dark theme")}</Item>
                <Item value="theme light" onSelect={() => run(() => ui().setTheme("light"))} icon={<Sun />}>{t("Light theme")}</Item>
                <Item value="toggle sidebar collapse" onSelect={() => run(() => ui().toggleSidebar())} icon={<PanelLeft />} hint="[">{t("Toggle sidebar")}</Item>
                <Item value="keyboard shortcuts help" onSelect={() => run(() => ui().setShortcutsOpen(true))} icon={<Hash />} hint="?">{t("Keyboard shortcuts")}</Item>
              </Command.Group>
            </Command.List>
          </Command>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function Item({ children, onSelect, icon, hint, value }: { children: React.ReactNode; onSelect: () => void; icon: React.ReactNode; hint?: string; value?: string }) {
  return (
    <Command.Item value={value} onSelect={onSelect} className="flex h-9 cursor-default items-center gap-2.5 rounded-md px-2.5 text-sm text-fg-1 data-[selected=true]:bg-bg-3 [&_svg]:size-4 [&_svg]:text-fg-3">
      {icon}
      <span className="flex-1 truncate">{children}</span>
      {hint ? <span className="flex gap-0.5">{hint.split(" ").map((k) => <Kbd key={k}>{k}</Kbd>)}</span> : null}
    </Command.Item>
  );
}
