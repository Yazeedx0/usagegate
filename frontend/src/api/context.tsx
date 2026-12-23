import { createContext, useContext, type ReactNode } from "react";
import type { UsageGateApi } from "./client";

const ApiContext = createContext<UsageGateApi | null>(null);

export function ApiProvider({ api, children }: { api: UsageGateApi; children: ReactNode }) {
  return <ApiContext.Provider value={api}>{children}</ApiContext.Provider>;
}

export function useApi(): UsageGateApi {
  const api = useContext(ApiContext);
  if (!api) throw new Error("useApi outside ApiProvider");
  return api;
}
