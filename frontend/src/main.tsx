import { QueryClientProvider } from "@tanstack/react-query";
import { StrictMode, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { RouterProvider } from "react-router";
import { Toaster } from "sonner";
import type { UsageGateApi } from "@/api/client";
import { ApiProvider } from "@/api/context";
import { createHttpApi } from "@/api/http";
import { createQueryClient } from "@/api/queries";
import { router } from "@/app/router";
import { SessionProvider } from "@/auth/session";
import { TooltipProvider } from "@/design/overlay";
import { applyTheme, useUi } from "@/state/ui";
import "@/styles/index.css";

const queryClient = createQueryClient();

async function createApi(): Promise<UsageGateApi> {
  // Demo mode is a build-time choice (`vite --mode demo`). Production bundles never include the
  // fixture module, and a failing live server never falls back to synthetic data.
  if (__DEMO__) {
    const { createDemoApi } = await import("@/demo/api");
    return createDemoApi();
  }
  return createHttpApi({
    onSessionExpired: () => {
      queryClient.setQueryData(["session"], null);
    },
  });
}

function PreferencesSync() {
  const theme = useUi((s) => s.theme);
  const language = useUi((s) => s.language);
  const density = useUi((s) => s.density);
  const designPreview = useUi((s) => s.designPreview);
  useEffect(() => {
    applyTheme(theme);
    if (theme !== "system") return;
    const mq = window.matchMedia("(prefers-color-scheme: light)");
    const on = () => applyTheme("system");
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, [theme]);
  useEffect(() => {
    document.documentElement.lang = language;
    document.documentElement.dir = language === "ar" ? "rtl" : "ltr";
  }, [language]);
  useEffect(() => {
    document.documentElement.dataset.density = density;
  }, [density]);
  useEffect(() => {
    // The attribute is the only switch: removing it restores the established design exactly.
    if (designPreview) document.documentElement.dataset.design = "finance";
    else delete document.documentElement.dataset.design;
  }, [designPreview]);
  return null;
}

void createApi().then((api) => {
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <ApiProvider api={api}>
        <QueryClientProvider client={queryClient}>
          <SessionProvider>
            <TooltipProvider delayDuration={250}>
              <PreferencesSync />
              <RouterProvider router={router} />
              <Toaster
                position="bottom-right"
                toastOptions={{ className: "!bg-bg-1 !border-line-strong !text-fg-1 !text-[13px] !shadow-pop", descriptionClassName: "!text-fg-3" }}
              />
            </TooltipProvider>
          </SessionProvider>
        </QueryClientProvider>
      </ApiProvider>
    </StrictMode>,
  );
});
