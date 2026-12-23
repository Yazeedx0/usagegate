import { Bell, CalendarRange, ChevronDown, ChevronRight, Languages, Menu as MenuIcon, Monitor, Moon, Sparkles, Sun, FlaskConical, Search } from "lucide-react";
import { useState } from "react";
import { useT } from "@/i18n";
import { Link, useLocation } from "react-router";
import { create } from "zustand";
import { useApi } from "@/api/context";
import { useRecords } from "@/api/queries";
import type { AlertRow } from "@/api/types";
import { Menu, MenuContent, MenuLabel, MenuRadioGroup, MenuRadioItem, MenuTrigger, Popover, PopoverContent, PopoverTrigger, Tip } from "@/design/overlay";
import { Button, IconButton, Input, Kbd } from "@/design/primitives";
import { Badge } from "@/design/status";
import { cn } from "@/lib/cn";
import { DAY, PRESETS, rangeLabel, relative, resolvePreset } from "@/lib/time";
import { useUi, type ThemePref } from "@/state/ui";
import { navFor } from "../nav";
import { alertTitle } from "@/features/alerts/describe";

/** Pages push extra breadcrumb segments (e.g. a selected project) here. */
export const useCrumbs = create<{ trail: { label: string; to?: string }[]; set: (t: { label: string; to?: string }[]) => void }>((set) => ({
  trail: [],
  set: (trail) => set({ trail }),
}));

/** Pages that read the shared date range. Elsewhere the picker would change nothing. */
const RANGED = new Set(["/", "/analytics", "/customers", "/projects", "/providers", "/ledger", "/agent"]);

export function Topbar({ onMenu }: { onMenu: () => void }) {
  const t = useT();
  const location = useLocation();
  const nav = navFor(location.pathname);
  const trail = useCrumbs((s) => s.trail);
  const api = useApi();
  const askAgent = useUi((s) => s.askAgent);
  const setPalette = useUi((s) => s.setPaletteOpen);
  const designPreview = useUi((s) => s.designPreview);
  const setDesignPreview = useUi((s) => s.setDesignPreview);

  return (
    <header className="sticky top-0 z-30 flex h-12 shrink-0 items-center gap-2 border-b border-line bg-bg-shell/90 px-3 backdrop-blur-md sm:px-4">
      <IconButton label="Open navigation" className="lg:hidden" onClick={onMenu}><MenuIcon className="size-4" /></IconButton>
      <nav aria-label={t("Breadcrumb")} className="flex min-w-0 items-center gap-1 text-[13px]">
        <span className="hidden text-fg-3 sm:inline">{nav ? t(nav.group) : null}</span>
        {nav ? <ChevronRight className="hidden size-3.5 shrink-0 text-fg-4 sm:inline" /> : null}
        <Link to={nav?.path ?? "/"} className={cn("truncate", trail.length ? "text-fg-3 hover:text-fg-1" : "font-[560] text-fg-1")} aria-current={trail.length ? undefined : "page"}>
          {nav ? t(nav.label) : "UsageGate"}
        </Link>
        {trail.map((crumb, i) => (
          <span key={i} className="flex min-w-0 items-center gap-1">
            <ChevronRight className="size-3.5 shrink-0 text-fg-4" />
            {crumb.to && i < trail.length - 1 ? (
              <Link to={crumb.to} className="truncate text-fg-3 hover:text-fg-1">{crumb.label}</Link>
            ) : (
              <span className="truncate font-[560] text-fg-1" aria-current={i === trail.length - 1 ? "page" : undefined}>{crumb.label}</span>
            )}
          </span>
        ))}
      </nav>

      <div className="ms-auto flex items-center gap-1.5">
        {designPreview ? (
          <Button size="sm" variant="outline" title={t("Turn the design preview off")} onClick={() => setDesignPreview(false)} className="border-accent-line">
            {t("Design preview")} · {t("Turn off")}
          </Button>
        ) : null}
        {api.mode === "demo" ? (
          <Tip content="Synthetic data generated in the browser. No server, no real spend. Agent answers are simulated.">
            <span><Badge tone="provisional" icon={<FlaskConical />} className="max-sm:hidden">Demo data</Badge></span>
          </Tip>
        ) : null}
        {RANGED.has(nav?.path ?? "") ? <RangePicker /> : null}
        <IconButton label="Open command palette" className="lg:hidden" onClick={() => setPalette(true)}><Search className="size-4" /></IconButton>
        <Notifications />
        <LanguageToggle />
        <ThemeMenu />
        <Button size="sm" variant="outline" className="max-sm:hidden" title="Ask agent (⌘J)" icon={<Sparkles className="size-3.5 text-accent" />} onClick={() => askAgent(null)}>
          Ask agent
        </Button>
        <IconButton label="Ask agent" className="sm:hidden" onClick={() => askAgent(null)}><Sparkles className="size-4 text-accent" /></IconButton>
      </div>
    </header>
  );
}

export function RangePicker({ compact }: { compact?: boolean }) {
  const range = useUi((s) => s.range);
  const setRange = useUi((s) => s.setRange);
  const [open, setOpen] = useState(false);
  const [from, setFrom] = useState(range.start.slice(0, 10));
  const [to, setTo] = useState(new Date(Date.parse(range.end) - 1).toISOString().slice(0, 10));
  const applyCustom = () => {
    const s = Date.parse(`${from}T00:00:00Z`);
    const e = Date.parse(`${to}T00:00:00Z`) + DAY;
    if (!Number.isFinite(s) || !Number.isFinite(e) || e <= s || e - s > 366 * DAY) return;
    setRange({ preset: "custom", start: new Date(s).toISOString(), end: new Date(e).toISOString() });
    setOpen(false);
  };
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button size="sm" variant="outline" icon={<CalendarRange className="size-3.5 text-fg-3" />} aria-label={`Date range: ${rangeLabel(range)}`}>
          <span className={cn(compact ? "hidden" : "hidden sm:inline")}>{rangeLabel(range)}</span>
          <span className={cn(compact ? "" : "sm:hidden")}>{PRESETS.find((p) => p.value === range.preset)?.short ?? "Custom"}</span>
          <ChevronDown className="size-3 text-fg-3" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-72 p-1.5">
        <div className="grid grid-cols-2 gap-0.5">
          {PRESETS.map((p) => (
            <button
              key={p.value}
              type="button"
              onClick={() => {
                setRange(resolvePreset(p.value));
                setOpen(false);
              }}
              className={cn("h-7 rounded-md px-2 text-start text-[13px] hover:bg-bg-3", range.preset === p.value ? "bg-bg-3 font-[560] text-fg-1" : "text-fg-2")}
            >
              {p.label}
            </button>
          ))}
        </div>
        <div className="mt-1.5 border-t border-line px-1 pb-1 pt-2.5">
          <div className="eyebrow mb-1.5">Custom (UTC)</div>
          <div className="flex items-center gap-1.5">
            <Input type="date" value={from} onChange={(e) => setFrom(e.target.value)} aria-label="From date" className="h-7 text-xs" />
            <span className="text-fg-4">–</span>
            <Input type="date" value={to} onChange={(e) => setTo(e.target.value)} aria-label="To date" className="h-7 text-xs" />
          </div>
          <Button size="sm" variant="primary" className="mt-2 w-full" onClick={applyCustom}>Apply range</Button>
          <p className="mt-1.5 text-[10.5px] text-fg-4">Server limit: 366 days per query.</p>
        </div>
      </PopoverContent>
    </Popover>
  );
}

function LanguageToggle() {
  const language = useUi((s) => s.language);
  const setLanguage = useUi((s) => s.setLanguage);
  return <IconButton label={language === "en" ? "Switch to Arabic" : "التبديل إلى الإنجليزية"} onClick={() => setLanguage(language === "en" ? "ar" : "en")}><Languages className="size-4" /><span className="sr-only">{language === "en" ? "English" : "العربية"}</span></IconButton>;
}

function ThemeMenu() {
  const theme = useUi((s) => s.theme);
  const setTheme = useUi((s) => s.setTheme);
  const Icon = theme === "light" ? Sun : theme === "dark" ? Moon : Monitor;
  return (
    <Menu>
      <MenuTrigger asChild>
        <IconButton label="Theme"><Icon className="size-4" /></IconButton>
      </MenuTrigger>
      <MenuContent className="w-44">
        <MenuLabel>Theme</MenuLabel>
        <MenuRadioGroup value={theme} onValueChange={(v) => setTheme(v as ThemePref)}>
          <MenuRadioItem value="system">System</MenuRadioItem>
          <MenuRadioItem value="dark">Dark</MenuRadioItem>
          <MenuRadioItem value="light">Light</MenuRadioItem>
        </MenuRadioGroup>
      </MenuContent>
    </Menu>
  );
}

function Notifications() {
  const alerts = useRecords("alerts", { limit: 20 }, { refetchInterval: 60_000 });
  const seenAt = useUi((s) => s.notificationsSeenAt);
  const markSeen = useUi((s) => s.markNotificationsSeen);
  const askAgent = useUi((s) => s.askAgent);
  const items = (alerts.data?.items ?? []) as AlertRow[];
  const unread = items.filter((a) => !seenAt || a.created_at > seenAt).length;
  return (
    <Popover onOpenChange={(o) => { if (!o) markSeen(); }}>
      <PopoverTrigger asChild>
        <IconButton label={unread ? `Notifications, ${unread} unread` : "Notifications"} className="relative">
          <Bell className="size-4" />
          {unread ? <span className="absolute -end-0.5 -top-0.5 flex h-4 min-w-4 items-center justify-center rounded-full border-2 border-bg-shell bg-danger px-0.5 text-[9px] leading-none font-[650] text-on-danger">{unread > 9 ? "9+" : unread}</span> : null}
        </IconButton>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-[min(380px,calc(100vw-16px))] p-0">
        <div className="flex items-center justify-between border-b border-line px-3 py-2">
          <span className="text-sm font-[600]">Notifications</span>
          <Link to="/alerts" className="text-xs text-accent hover:underline">All alerts</Link>
        </div>
        <ul className="max-h-[60vh] divide-y divide-line overflow-y-auto">
          {alerts.isPending ? <li className="p-4 text-xs text-fg-3">Loading…</li> : null}
          {alerts.isError ? <li className="p-4 text-xs text-fg-3">Alerts are unavailable for this account.</li> : null}
          {!alerts.isPending && !alerts.isError && items.length === 0 ? <li className="p-6 text-center text-xs text-fg-3">No alerts. Thresholds and reconciliation discrepancies appear here.</li> : null}
          {items.map((a) => {
            const meta = alertTitle(a);
            const isNew = !seenAt || a.created_at > seenAt;
            return (
              <li key={a.alert_id} className="flex gap-2.5 px-3 py-2.5 hover:bg-bg-2">
                <span className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", isNew ? "bg-accent" : "bg-transparent")} aria-label={isNew ? "Unread" : undefined} />
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <Badge tone={meta.tone}>{meta.kind}</Badge>
                    <span className="text-[11px] text-fg-3">{relative(a.created_at)}</span>
                  </div>
                  <p className="mt-1 text-[13px] text-fg-1">{meta.title}</p>
                  <div className="mt-1.5 flex gap-3 text-xs">
                    <Link to={`/alerts?id=${a.alert_id}`} className="text-fg-3 hover:text-fg-1">Details</Link>
                    <button type="button" className="text-accent hover:underline" onClick={() => askAgent(meta.question, [{ id: `alert-${a.alert_id}`, kind: "alert", label: meta.kind }])}>Investigate with agent</button>
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
        <div className="flex items-center justify-between border-t border-line px-3 py-1.5 text-[10.5px] text-fg-4">
          <span>Marked read when closed</span>
          <Kbd>Esc</Kbd>
        </div>
      </PopoverContent>
    </Popover>
  );
}
