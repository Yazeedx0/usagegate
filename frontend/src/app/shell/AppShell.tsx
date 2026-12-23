import { AnimatePresence, motion } from "motion/react";
import { Suspense, useEffect, useState } from "react";
import { Navigate, Outlet, useLocation } from "react-router";
import { Dialog } from "radix-ui";
import { useSession } from "@/auth/session";
import { LogoMark } from "@/design/Logo";
import { Skeleton } from "@/design/primitives";
import { AgentPanel } from "@/features/agent/AgentPanel";
import { useUi } from "@/state/ui";
import { useRealtime } from "../realtime";
import { CommandPalette } from "./CommandPalette";
import { ShortcutsDialog, useGlobalShortcuts } from "./shortcuts";
import { Sidebar } from "./Sidebar";
import { Topbar, useCrumbs } from "./Topbar";

export function AppShell() {
  const { status } = useSession();
  const location = useLocation();
  const [mobileNav, setMobileNav] = useState(false);
  const agentOpen = useUi((s) => s.agentOpen);
  const setCrumbs = useCrumbs((s) => s.set);
  useRealtime();
  useGlobalShortcuts();

  useEffect(() => {
    setCrumbs([]);
    setMobileNav(false);
  }, [location.pathname, setCrumbs]);

  if (status === "loading") return <BootScreen />;
  if (status !== "authenticated") {
    return <Navigate to={`/login${status === "expired" ? "?expired=1" : ""}`} state={{ from: location.pathname + location.search }} replace />;
  }

  const onAgentPage = location.pathname.startsWith("/agent");

  return (
    <div className="flex h-dvh overflow-hidden bg-bg-0">
      <a href="#main" className="sr-only focus:not-sr-only focus:fixed focus:start-2 focus:top-2 focus:z-[100] focus:rounded-md focus:bg-bg-1 focus:px-3 focus:py-2">Skip to content</a>
      <div className="hidden lg:flex">
        <Sidebar />
      </div>
      <Dialog.Root open={mobileNav} onOpenChange={setMobileNav}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-[60] bg-[var(--scrim)] lg:hidden" />
          <Dialog.Content className="fixed inset-y-0 start-0 z-[61] flex data-[state=open]:animate-[slide-in_200ms_var(--ease-out-quint)] lg:hidden" aria-describedby={undefined}>
            <Dialog.Title className="sr-only">Navigation</Dialog.Title>
            <Sidebar mobile onNavigate={() => setMobileNav(false)} />
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>

      <div className="flex min-w-0 flex-1 flex-col">
        <Topbar onMenu={() => setMobileNav(true)} />
        <div className="flex min-h-0 flex-1">
          <main id="main" className="min-w-0 flex-1 overflow-y-auto" tabIndex={0}>
            <Suspense fallback={<PageSkeleton />}>
              <Outlet />
            </Suspense>
          </main>
          <AnimatePresence initial={false}>
            {agentOpen && !onAgentPage ? (
              <motion.aside
                key="agent"
                initial={{ width: 0, opacity: 0 }}
                animate={{ width: "auto", opacity: 1 }}
                exit={{ width: 0, opacity: 0 }}
                transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
                className="fixed inset-0 z-50 flex overflow-hidden border-s border-line bg-bg-1 md:static md:inset-auto md:z-auto"
                aria-label="FinOps agent"
              >
                <div className="flex h-full w-full md:w-[420px] xl:w-[460px]">
                  <AgentPanel />
                </div>
              </motion.aside>
            ) : null}
          </AnimatePresence>
        </div>
      </div>
      <CommandPalette />
      <ShortcutsDialog />
    </div>
  );
}

export function BootScreen() {
  return (
    <div className="flex h-dvh flex-col items-center justify-center gap-3 bg-bg-0 text-fg-3">
      <LogoMark size={36} animated className="text-fg-1" />
      <span className="text-xs">Verifying session…</span>
    </div>
  );
}

export function PageSkeleton() {
  return (
    <div className="mx-auto w-full max-w-[1480px] px-4 pt-6 sm:px-6 lg:px-8" aria-busy>
      <Skeleton className="h-7 w-56" />
      <Skeleton className="mt-2 h-4 w-96 max-w-full" />
      <div className="mt-6 grid gap-4 lg:grid-cols-3">
        <Skeleton className="h-72 lg:col-span-2" />
        <Skeleton className="h-72" />
      </div>
    </div>
  );
}
