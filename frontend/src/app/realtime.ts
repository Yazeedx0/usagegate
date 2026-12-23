import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { create } from "zustand";
import type { ConnectionStatus } from "@/api/client";
import { useApi } from "@/api/context";
import { invalidateResources } from "@/api/queries";
import { useSession } from "@/auth/session";

export const useConnection = create<{ status: ConnectionStatus; lastEvent: string | null; set: (s: ConnectionStatus) => void; touch: () => void }>((set) => ({
  status: "connecting",
  lastEvent: null,
  set: (status) => set({ status }),
  touch: () => set({ lastEvent: new Date().toISOString() }),
}));

/** One server-sent invalidation stream per session; events invalidate cached queries by resource. */
export function useRealtime() {
  const api = useApi();
  const client = useQueryClient();
  const { identity, markExpired } = useSession();
  const org = identity?.organization;
  useEffect(() => {
    if (!org) return;
    const { set, touch } = useConnection.getState();
    return api.subscribe(
      (event) => {
        touch();
        if (event.event === "revoked") markExpired();
        else invalidateResources(client, org, event.resources);
      },
      set,
    );
  }, [api, client, org, markExpired]);
}
