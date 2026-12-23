import { useT } from "@/i18n";
import { ChevronsUpDown, LogOut, PanelLeftClose, PanelLeftOpen, Search, Building2, Check, Plus } from "lucide-react";
import { motion } from "motion/react";
import { NavLink, useNavigate } from "react-router";
import { useApi } from "@/api/context";
import { useRecords } from "@/api/queries";
import { useSession } from "@/auth/session";
import { Wordmark, LogoMark } from "@/design/Logo";
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger, Tip } from "@/design/overlay";
import { IconButton, Kbd } from "@/design/primitives";
import { Dot } from "@/design/status";
import { cn } from "@/lib/cn";
import { useUi } from "@/state/ui";
import { NAV } from "../nav";
import { useConnection } from "../realtime";

export function Sidebar({ mobile, onNavigate }: { mobile?: boolean; onNavigate?: () => void }) {
  const t = useT();
  const collapsed = useUi((s) => s.sidebarCollapsed) && !mobile;
  const toggle = useUi((s) => s.toggleSidebar);
  const { isAdmin } = useSession();
  const groups = NAV.map((g) => ({ ...g, items: g.items.filter((i) => !i.adminOnly || isAdmin) })).filter((g) => g.items.length);

  return (
    <motion.aside
      initial={false}
      animate={{ width: collapsed ? 60 : 248 }}
      transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
      className={cn("flex h-full shrink-0 flex-col border-e border-line bg-bg-shell", mobile && "w-[264px]!")}
      aria-label={t("Primary")}
    >
      <div className={cn("flex h-12 items-center gap-2 px-3", collapsed && "justify-center px-0")}>
        {collapsed ? <LogoMark /> : <Wordmark />}
        {!collapsed && !mobile ? (
          <IconButton label="Collapse sidebar" size="xs" className="ms-auto" onClick={toggle}>
            <PanelLeftClose className="size-4" />
          </IconButton>
        ) : null}
      </div>

      <OrgSwitcher collapsed={collapsed} />

      {!collapsed ? (
        <div className="px-2 pb-2 pt-1">
          <button type="button" onClick={() => { onNavigate?.(); useUi.getState().setPaletteOpen(true); }} className="flex h-8 w-full items-center gap-2 rounded-md border border-transparent bg-bg-2 px-2 text-xs text-fg-3 hover:border-line hover:text-fg-1">
            <Search className="size-3.5" />
            <span className="flex-1 text-start">{t("Search")}<span className="sr-only">. {t("Open command palette")}</span></span>
            <span className="flex gap-0.5" dir="ltr" aria-hidden="true"><Kbd>⌘</Kbd><Kbd>K</Kbd></span>
          </button>
        </div>
      ) : null}

      <nav className="min-h-0 flex-1 overflow-y-auto px-2 pb-3" aria-label={t("Main navigation")}>
        {groups.map((g) => (
          <div key={g.label} className="mt-3 first:mt-1">
            {!collapsed ? <div className="eyebrow px-2 pb-1 !text-[10px]">{t(g.label)}</div> : <div className="mx-2 mb-2 h-px bg-line" />}
            <ul className="flex flex-col gap-px">
              {g.items.map((item) => {
                const Icon = item.icon;
                const link = (
                  <NavLink
                    to={item.path}
                    end={item.path === "/"}
                    onClick={onNavigate}
                    className={({ isActive }) =>
                      cn(
                        "group relative flex h-7 items-center gap-2.5 rounded-md px-2 text-[13px] transition-colors",
                        collapsed && "justify-center px-0",
                        isActive ? "bg-bg-3 font-[560] text-fg-1" : "text-fg-2 hover:bg-bg-2 hover:text-fg-1",
                      )
                    }
                  >
                    {({ isActive }) => (
                      <>
                        {isActive ? <motion.span layoutId="nav-active" className="absolute inset-y-1.5 start-0 w-[2px] rounded-full bg-accent" /> : null}
                        <Icon className={cn("size-4 shrink-0", isActive ? "text-accent" : "text-fg-3 group-hover:text-fg-2", item.path === "/agent" && !isActive && "text-accent/80")} />
                        {!collapsed ? <span className="truncate">{t(item.label)}</span> : <span className="sr-only">{t(item.label)}</span>}
                      </>
                    )}
                  </NavLink>
                );
                return <li key={item.path}>{collapsed ? <Tip content={t(item.label)} side="right">{link}</Tip> : link}</li>;
              })}
            </ul>
          </div>
        ))}
      </nav>

      <SidebarFooter collapsed={collapsed} />
      {collapsed ? (
        <div className="flex justify-center pb-3">
          <IconButton label="Expand sidebar" size="sm" onClick={toggle}><PanelLeftOpen className="size-4" /></IconButton>
        </div>
      ) : null}
    </motion.aside>
  );
}

function OrgSwitcher({ collapsed }: { collapsed: boolean }) {
  const t = useT();
  const { identity, signOut } = useSession();
  const orgs = useRecords("organizations", { limit: 5 });
  const remembered = useUi((s) => s.rememberedOrgs);
  const api = useApi();
  const navigate = useNavigate();
  const name = orgs.data?.items[0]?.name ?? "Organization";
  const initials = name.split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
  const others = remembered.filter((o) => o.id !== identity?.organization);
  // Sessions are bound to one organization. Switching signs in again with that organization.
  const switchTo = async (org?: string) => {
    await signOut();
    navigate(`/login${org ? `?org=${org}` : ""}`);
  };
  return (
    <div className={cn("px-2 pb-1", collapsed && "flex justify-center")}>
      <Menu>
        <MenuTrigger asChild>
          <button
            type="button"
            className={cn("flex h-11 w-full items-center gap-2 rounded-md border border-line bg-bg-1 px-2 text-start hover:border-line-strong", collapsed && "size-9! justify-center px-0")}
            title={t("Switch organization")}
          >
            <span className="flex size-5 shrink-0 items-center justify-center rounded-[5px] bg-accent-soft text-[10px] font-[650] text-accent">{initials}</span>
            {!collapsed ? (
              <>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-[13px] font-[560] text-fg-1">{name}</span>
                  <span className="block truncate text-[11px] text-fg-3">{api.mode === "demo" ? t("Demo environment") : t("Self-hosted")} · {identity?.role}</span>
                  <span className="sr-only">. {t("Switch organization")}</span>
                </span>
                <ChevronsUpDown className="size-3.5 text-fg-3" />
              </>
            ) : null}
          </button>
        </MenuTrigger>
        <MenuContent align="start" className="w-64">
          <MenuLabel>{t("Current organization")}</MenuLabel>
          <MenuItem icon={<Building2 />} shortcut={<Check className="size-3.5 text-accent" />}>{name}</MenuItem>
          {others.length ? <MenuSeparator /> : null}
          {others.map((o) => (
            <MenuItem key={o.id} icon={<Building2 />} onSelect={() => void switchTo(o.id)}>{o.name}</MenuItem>
          ))}
          <MenuSeparator />
          <MenuItem icon={<Plus />} onSelect={() => void switchTo()}>{t("Sign in to another organization")}</MenuItem>
        </MenuContent>
      </Menu>
    </div>
  );
}

function SidebarFooter({ collapsed }: { collapsed: boolean }) {
  const t = useT();
  const navigate = useNavigate();
  const { identity, signOut } = useSession();
  const status = useConnection((s) => s.status);
  const api = useApi();
  const tone = status === "open" ? "ok" : status === "closed" ? "danger" : "warn";
  const label = t(status === "open" ? "Live updates connected" : status === "closed" ? "Live updates disconnected" : status === "reconnecting" ? "Reconnecting live updates" : "Connecting live updates");
  return (
    <div className={cn("border-t border-line p-2", collapsed && "flex flex-col items-center gap-1")}>
      <Menu>
        <MenuTrigger asChild>
          <button type="button" className={cn("flex h-11 w-full items-center gap-2 rounded-md px-1.5 text-start hover:bg-bg-2", collapsed && "size-9! justify-center")} title={t("Account menu")}>
            <span className="relative flex size-7 shrink-0 items-center justify-center rounded-full bg-bg-3 text-[10px] font-[650] text-fg-2">
              {(identity?.login ?? "?").slice(0, 2).toUpperCase()}
              <span className="absolute -bottom-0.5 -end-0.5 flex rounded-full border-2 border-bg-shell" title={label}><Dot tone={tone} /></span>
            </span>
            {!collapsed ? (
              <span className="min-w-0 flex-1">
                <span className="block truncate text-xs text-fg-1">{identity?.login}</span>
                <span className="block truncate text-[11px] text-fg-3">{label}</span>
                <span className="sr-only">. {t("Account menu")}</span>
              </span>
            ) : <span className="sr-only">{t("Account menu")}</span>}
          </button>
        </MenuTrigger>
        <MenuContent align="start" className="w-60">
          <MenuLabel>{identity?.login}</MenuLabel>
          <MenuItem onSelect={() => navigate("/settings")}>{t("Account & password")}</MenuItem>
          <MenuItem onSelect={() => useUi.getState().setShortcutsOpen(true)} shortcut="?">{t("Keyboard shortcuts")}</MenuItem>
          <MenuSeparator />
          <MenuItem icon={<LogOut />} onSelect={() => void signOut()}>{api.mode === "demo" ? t("Sign out of demo") : t("Sign out")}</MenuItem>
        </MenuContent>
      </Menu>
    </div>
  );
}
