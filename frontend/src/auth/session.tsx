import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { useApi } from "@/api/context";
import { isApiError } from "@/api/errors";
import type { Identity } from "@/api/types";

interface SessionValue {
  identity: Identity | null;
  status: "loading" | "authenticated" | "anonymous" | "expired";
  isAdmin: boolean;
  /** The session could not be checked, for example because the server is down. */
  unreachable: boolean;
  recheck: () => void;
  signIn: (input: { organization: string; login: string; password: string }) => Promise<Identity>;
  signOut: () => Promise<void>;
  markExpired: () => void;
}

const SessionContext = createContext<SessionValue | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const api = useApi();
  const client = useQueryClient();
  const [expired, setExpired] = useState(false);

  // The identity is cached under ["session"]; other query keys are prefixed with its org.
  const me = useQuery({
    queryKey: ["session"],
    queryFn: async () => {
      try {
        return await api.me();
      } catch (error) {
        if (isApiError(error) && error.kind === "unauthenticated") return null;
        throw error;
      }
    },
    staleTime: Infinity,
    retry: false,
  });

  const dropTenantData = useCallback(() => {
    void client.cancelQueries({ predicate: (q) => q.queryKey[0] !== "session" });
    client.removeQueries({ predicate: (q) => q.queryKey[0] !== "session" });
    client.getMutationCache().clear();
  }, [client]);

  const signIn = useCallback(
    async (input: { organization: string; login: string; password: string }) => {
      const challenge = await api.challenge();
      const identity = await api.login(input, challenge);
      // Drop every cached tenant query before exposing the new session. The session query itself is
      // kept (not cleared) so the mounted observer sees the new identity and the route guards re-render.
      dropTenantData();
      // A still-running /me probe would otherwise resolve later and overwrite the new identity with null.
      await client.cancelQueries({ queryKey: ["session"] });
      client.setQueryData(["session"], identity);
      setExpired(false);
      return identity;
    },
    [api, client, dropTenantData],
  );

  const signOut = useCallback(async () => {
    try {
      await api.logout();
    } finally {
      dropTenantData();
      client.setQueryData(["session"], null);
    }
  }, [api, client, dropTenantData]);

  const markExpired = useCallback(() => {
    setExpired(true);
    client.setQueryData(["session"], null);
  }, [client]);

  const { refetch } = me;
  const value = useMemo<SessionValue>(() => {
    const identity = me.data ?? null;
    const status = me.isPending ? "loading" : identity ? "authenticated" : expired ? "expired" : "anonymous";
    return { identity, status, isAdmin: identity?.role === "admin", unreachable: me.isError, recheck: () => void refetch(), signIn, signOut, markExpired };
  }, [me.data, me.isPending, me.isError, refetch, expired, signIn, signOut, markExpired]);

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionValue {
  const s = useContext(SessionContext);
  if (!s) throw new Error("useSession outside SessionProvider");
  return s;
}
