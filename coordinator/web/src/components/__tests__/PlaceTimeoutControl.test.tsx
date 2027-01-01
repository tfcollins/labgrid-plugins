import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import PlaceTimeoutControl from "../PlaceTimeoutControl";
import { api } from "../../api/client";
import { useAuth } from "../../auth/AuthContext";

vi.mock("../../api/client", () => ({
  api: {
    getPlaceTimeouts: vi.fn(),
    setDefaultPlaceTimeout: vi.fn(),
    setPlaceTimeout: vi.fn(),
  },
}));
vi.mock("../../auth/AuthContext", () => ({ useAuth: vi.fn() }));

const H = 3600;
const asUser = (role: "admin" | "user" | null) =>
  vi.mocked(useAuth).mockReturnValue({
    user: role ? { id: 1, username: "u", role } : null,
  } as unknown as ReturnType<typeof useAuth>);

const wrap = (ui: React.ReactNode) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <ChakraProvider>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </ChakraProvider>
  );
};

describe("PlaceTimeoutControl", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getPlaceTimeouts).mockResolvedValue({
      default_seconds: 8 * H,
      overrides: { soak: 0 },
    });
  });

  it("shows a place following the default, read-only for a non-admin", async () => {
    asUser("user");
    render(wrap(<PlaceTimeoutControl placeName="tron" />));
    expect(await screen.findByText("8h (default)")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /change/i })).not.toBeInTheDocument();
  });

  it("shows a per-place override", async () => {
    asUser("user");
    render(wrap(<PlaceTimeoutControl placeName="soak" />));
    expect(await screen.findByText("no limit (this place)")).toBeInTheDocument();
  });

  it("lets an admin set a place override from a preset", async () => {
    asUser("admin");
    vi.mocked(api.setPlaceTimeout).mockResolvedValue({
      default_seconds: 8 * H,
      overrides: { soak: 0, tron: 24 * H },
    });
    render(wrap(<PlaceTimeoutControl placeName="tron" />));
    fireEvent.click(await screen.findByRole("button", { name: /change/i }));
    fireEvent.change(await screen.findByLabelText("Release the place after"), {
      target: { value: `${24 * H}` },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.setPlaceTimeout).toHaveBeenCalledWith("tron", 24 * H));
    expect(await screen.findByText("1d (this place)")).toBeInTheDocument();
  });

  it("clears an override when the admin picks the default", async () => {
    asUser("admin");
    vi.mocked(api.setPlaceTimeout).mockResolvedValue({ default_seconds: 8 * H, overrides: {} });
    render(wrap(<PlaceTimeoutControl placeName="soak" />));
    fireEvent.click(await screen.findByRole("button", { name: /change/i }));
    fireEvent.change(await screen.findByLabelText("Release the place after"), {
      target: { value: "default" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.setPlaceTimeout).toHaveBeenCalledWith("soak", null));
  });

  it("edits the default with custom hours and rejects values out of range", async () => {
    asUser("admin");
    vi.mocked(api.setDefaultPlaceTimeout).mockResolvedValue({
      default_seconds: 12 * H,
      overrides: { soak: 0 },
    });
    render(wrap(<PlaceTimeoutControl />));
    fireEvent.click(await screen.findByRole("button", { name: /default hold limit: 8h/i }));
    const select = await screen.findByLabelText("Release the place after");
    expect(screen.queryByRole("option", { name: /^Default/ })).not.toBeInTheDocument();
    fireEvent.change(select, { target: { value: "custom" } });
    const hours = await screen.findByLabelText("Hours");
    fireEvent.change(hours, { target: { value: "0.1" } });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.change(hours, { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(api.setDefaultPlaceTimeout).toHaveBeenCalledWith(12 * H));
  });

  it("shows the default as plain text to a non-admin", async () => {
    asUser(null);
    render(wrap(<PlaceTimeoutControl />));
    expect(await screen.findByText(/Default hold limit: 8h/)).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });
});
