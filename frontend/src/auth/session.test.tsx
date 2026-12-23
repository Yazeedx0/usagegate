import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { UsageGateApi } from "@/api/client";
import { ApiProvider } from "@/api/context";
import { ApiError } from "@/api/errors";
import type { Identity } from "@/api/types";
import { SessionProvider, useSession } from "./session";

const identity = {
  organization: "7c6df7e1-2d72-4430-b9ca-472c55c657a5",
  login: "ops",
  csrf: "csrf-token",
  role: "admin",
  subtree: null,
  session: "4804db22-e809-4ae1-88a9-23eb34ed4a8d",
} as Identity;

function fakeApi(): UsageGateApi {
  return {
    mode: "live",
    me: vi.fn().mockRejectedValue(new ApiError("unauthenticated", "Not signed in", 401)),
    challenge: vi.fn().mockResolvedValue("challenge"),
    login: vi.fn().mockResolvedValue(identity),
    logout: vi.fn().mockResolvedValue(undefined),
  } as unknown as UsageGateApi;
}

function Probe({ onReady }: { onReady: (s: ReturnType<typeof useSession>) => void }) {
  const session = useSession();
  onReady(session);
  const tenant = useQuery({ queryKey: [identity.organization, "tenant"], queryFn: () => "cached", enabled: session.status === "authenticated" });
  return <div>status:{session.status} tenant:{tenant.data ?? "none"}</div>;
}

function setup(meError?: ApiError) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const api = fakeApi();
  if (meError) vi.mocked(api.me).mockRejectedValue(meError);
  let current!: ReturnType<typeof useSession>;
  render(
    <QueryClientProvider client={client}>
      <ApiProvider api={api}>
        <SessionProvider>
          <Probe onReady={(s) => (current = s)} />
        </SessionProvider>
      </ApiProvider>
    </QueryClientProvider>,
  );
  return { client, api, session: () => current };
}

describe("SessionProvider", () => {
  // Regression: clearing the whole cache on sign-in detached the mounted session observer, so a
  // successful login against a live server left the console on the sign-in page.
  it("becomes authenticated after a successful sign-in", async () => {
    const { session } = setup();
    await screen.findByText(/status:anonymous/);
    await act(() => session().signIn({ organization: identity.organization, login: "ops", password: "x".repeat(16) }));
    await waitFor(() => expect(screen.getByText(/status:authenticated/)).toBeInTheDocument());
    expect(session().isAdmin).toBe(true);
  });

  it("drops tenant data but stays observable across sign-out", async () => {
    const { session, client } = setup();
    await act(() => session().signIn({ organization: identity.organization, login: "ops", password: "x".repeat(16) }));
    await screen.findByText(/tenant:cached/);
    await act(() => session().signOut());
    await waitFor(() => expect(screen.getByText(/status:anonymous/)).toBeInTheDocument());
    expect(client.getQueryData([identity.organization, "tenant"])).toBeUndefined();
  });

  it("reports an unreachable server instead of a plain signed-out state", async () => {
    const { api, session } = setup(new ApiError("unavailable", "Bad gateway", 502));
    await waitFor(() => expect(session().unreachable).toBe(true));
    vi.mocked(api.me).mockResolvedValue(identity);
    act(() => session().recheck());
    await waitFor(() => expect(session().status).toBe("authenticated"));
    expect(session().unreachable).toBe(false);
  });
});
