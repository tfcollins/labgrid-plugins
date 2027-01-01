// src/pages/__tests__/Places.test.tsx
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import theme from "../../theme";
import Places from "../Places";

const state = vi.hoisted(() => ({
  user: null as { username: string; role: string } | null,
  /** Dashboard user who owns the hold on "p-held"; null = held from outside. */
  heldBy: null as string | null,
  release: vi.fn(),
  acquire: vi.fn(),
}));

vi.mock("../../api/ws", () => ({ useWebSocket: () => {} }));
vi.mock("../../hooks/usePlaces", () => ({
  usePlaces: () => ({
    isLoading: false,
    data: [
      { name: "p-free", tags: {}, matches: [], acquired: null, aliases: [], comment: "", acquired_resources: [] },
      {
        name: "p-held", tags: {}, matches: [], acquired: "travis", aliases: [], comment: "",
        acquired_resources: [], acquired_username: state.heldBy, acquired_at: 1_700_000_000 - 3 * 3600,
      },
    ],
  }),
  useDeletePlace: () => ({ mutate: vi.fn() }),
  useAcquirePlace: () => ({ mutateAsync: state.acquire }),
  useReleasePlace: () => ({ mutateAsync: state.release }),
}));
vi.mock("../../hooks/usePlaceTimeouts", () => ({
  usePlaceTimeouts: () => ({ data: { default_seconds: 8 * 3600, overrides: {} } }),
  useNowSeconds: () => 1_700_000_000,
  useSetDefaultPlaceTimeout: () => ({ mutate: vi.fn(), isPending: false }),
  useSetPlaceTimeout: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../auth/AuthContext", () => ({ useAuth: () => ({ user: state.user }) }));
vi.mock("../../hooks/useRelationships", () => ({
  useRelationships: () => ({
    placeToExporters: new Map([["p-free", [{ name: "exp1", online: true }]], ["p-held", [{ name: "exp1", online: true }]]]),
    placeToMissingMatches: new Map(),
    placeHealth: new Map([["p-free", "ready"], ["p-held", "held"]]),
  }),
}));

const wrap = (ui: React.ReactNode) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <ChakraProvider theme={theme}>
      <QueryClientProvider client={qc}><MemoryRouter>{ui}</MemoryRouter></QueryClientProvider>
    </ChakraProvider>
  );
};

describe("Places", () => {
  beforeEach(() => {
    localStorage.clear();
    state.user = null;
    state.heldBy = null;
    state.release.mockReset();
    state.acquire.mockReset();
  });
  it("shows how long a place has been held and when it is released", () => {
    render(wrap(<Places />));
    expect(screen.getByText("held 3h · auto-release in 5h")).toBeInTheDocument();
    expect(screen.getByText("Default hold limit: 8h")).toBeInTheDocument();
  });
  it("offers no release to a user who does not hold the place", () => {
    state.user = { username: "alice", role: "user" };
    render(wrap(<Places />));
    expect(screen.queryByRole("button", { name: "Release" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Force release" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Acquire" })).toBeInTheDocument();
  });
  it("offers a plain release to the dashboard user who holds the place", () => {
    state.user = { username: "alice", role: "user" };
    state.heldBy = "alice";
    render(wrap(<Places />));
    fireEvent.click(screen.getByRole("button", { name: "Release" }));
    expect(state.release).toHaveBeenCalledWith("p-held");
  });
  it("offers an admin a plain release of their own place, not a forced one", () => {
    state.user = { username: "rooty", role: "admin" };
    state.heldBy = "rooty";
    render(wrap(<Places />));
    expect(screen.queryByRole("button", { name: "Force release" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Release" }));
    expect(state.release).toHaveBeenCalledWith("p-held");
  });
  it("makes an admin confirm a force release of someone else's place", async () => {
    state.user = { username: "rooty", role: "admin" };
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    render(wrap(<Places />));
    const button = screen.getByRole("button", { name: "Force release" });
    fireEvent.click(button);
    expect(state.release).not.toHaveBeenCalled();
    fireEvent.click(button);
    await waitFor(() =>
      expect(state.release).toHaveBeenCalledWith({
        name: "p-held",
        force: true,
        expectedHolder: "travis",
        expectedAcquiredAt: 1_700_000_000 - 3 * 3600,
      }),
    );
    confirm.mockRestore();
  });
  it("sends one acquire for a double click", async () => {
    state.user = { username: "alice", role: "user" };
    let finish!: () => void;
    state.acquire.mockImplementation(() => new Promise<void>((resolve) => (finish = resolve)));
    render(wrap(<Places />));
    const button = screen.getByRole("button", { name: "Acquire" });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(state.acquire).toHaveBeenCalledTimes(1);
    finish();
    await waitFor(() => expect(screen.getByRole("button", { name: "Acquire" })).not.toBeDisabled());
  });
  it("renders status pills with the expected labels", () => {
    render(wrap(<Places />));
    expect(screen.getByText("ready")).toBeInTheDocument();
    expect(screen.getByText("held")).toBeInTheDocument();
  });
  it("renders the spec-sheet table foot summary", () => {
    render(wrap(<Places />));
    expect(screen.getByText(/2 of 2 · 1 free · 1 acquired/)).toBeInTheDocument();
  });
});
