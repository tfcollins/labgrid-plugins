import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import PlaceDetail from "../PlaceDetail";
import { api as mockedApi } from "../../api/client";

vi.mock("../../api/client", () => ({
  api: {
    getPlace: vi.fn().mockResolvedValue({
      name: "vcu118-lab1",
      aliases: [],
      comment: "",
      tags: { "board-location": "rackA", carrier: "zcu102" },
      matches: [],
      acquired: null,
      acquired_resources: [],
      allowed: [],
      created: 0,
      changed: 0,
      reservation: null,
      acquired_username: null,
    }),
    getResources: vi.fn().mockResolvedValue([
      { exporter: "lab1-host", group: "VCU118_AD9081", cls: "NetworkSerialPort",
        name: "NetworkSerialPort", params: { host: "h", port: 9000 }, acquired: null, avail: true },
    ]),
    acquirePlace: vi.fn().mockResolvedValue({ acquired: "vcu118-lab1" }),
    releasePlace: vi.fn().mockResolvedValue({ released: "vcu118-lab1" }),
    setPlaceTags: vi.fn().mockResolvedValue({}),
    getPlaceTimeouts: vi.fn().mockResolvedValue({ default_seconds: 8 * 3600, overrides: {} }),
    recoverPlace: vi.fn().mockResolvedValue({ ok: true }),
  },
}));

vi.mock("../../api/netbox", () => ({
  netboxApi: {
    getPlace: vi.fn().mockResolvedValue({
      configured: true,
      matched: false,
      device: null,
      error: null,
    }),
  },
}));

const auth = vi.hoisted(() => ({ user: { username: "alice", role: "user" } }));
vi.mock("../../auth/AuthContext", () => ({
  useAuth: () => ({ user: auth.user, loading: false }),
}));

/** The place as held from outside the dashboard (a CI runner) for three hours. */
const heldByRunner = () => ({
  name: "vcu118-lab1",
  aliases: [],
  comment: "",
  tags: {},
  matches: [],
  acquired: "ci-host/runner",
  acquired_resources: [],
  allowed: [],
  created: 0,
  changed: 0,
  reservation: null,
  acquired_username: null,
  acquired_at: Date.now() / 1000 - 3.5 * 3600,
});

const freePlace = {
  name: "vcu118-lab1",
  aliases: [],
  comment: "",
  tags: { "board-location": "rackA", carrier: "zcu102" },
  matches: [],
  acquired: null,
  acquired_resources: [],
  allowed: [],
  created: 0,
  changed: 0,
  reservation: null,
  acquired_username: null,
};

const wrap = (ui: React.ReactNode) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <ChakraProvider>
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/places/vcu118-lab1"]}>
          <Routes>
            <Route path="/places/:name" element={ui} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ChakraProvider>
  );
};

describe("PlaceDetail", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth.user = { username: "alice", role: "user" };
    // Tests that swap in a held place must not leak it into the next one.
    vi.mocked(mockedApi.getPlace).mockReset().mockResolvedValue(freePlace as never);
  });

  it("shows the hold limit the place follows", async () => {
    render(wrap(<PlaceDetail />));
    expect(await screen.findByText("8h (default)")).toBeInTheDocument();
  });

  it("names an outside holder and its countdown, and offers no acquire or force release to a user", async () => {
    const { api } = await import("../../api/client");
    vi.mocked(api.getPlace).mockResolvedValue(heldByRunner() as never);
    render(wrap(<PlaceDetail />));
    expect(await screen.findByText("held by ci-host/runner")).toBeInTheDocument();
    // Seconds tick between building the fixture and rendering it.
    expect(
      await screen.findByText(/^held 3h 30m · auto-release in 4h (29|30)m$/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^acquire$/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /force release/i })).not.toBeInTheDocument();
  });

  it("lets an admin force release after confirming", async () => {
    const { api } = await import("../../api/client");
    auth.user = { username: "rooty", role: "admin" };
    vi.mocked(api.getPlace).mockResolvedValue(heldByRunner() as never);
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    render(wrap(<PlaceDetail />));
    const button = await screen.findByRole("button", { name: /force release/i });
    fireEvent.click(button);
    expect(api.releasePlace).not.toHaveBeenCalled();
    fireEvent.click(button);
    await waitFor(() =>
      expect(api.releasePlace).toHaveBeenCalledWith("vcu118-lab1", {
        force: true,
        expectedHolder: "ci-host/runner",
        expectedAcquiredAt: expect.any(Number),
      }),
    );
    expect(confirm.mock.calls[0][0]).toContain("ci-host/runner");
    confirm.mockRestore();
  });

  it("shows acquire button when no owner", async () => {
    render(wrap(<PlaceDetail />));
    expect(await screen.findByRole("button", { name: /acquire/i })).toBeInTheDocument();
  });

  it("calls acquirePlace on click", async () => {
    const { api } = await import("../../api/client");
    render(wrap(<PlaceDetail />));
    fireEvent.click(await screen.findByRole("button", { name: /acquire/i }));
    await waitFor(() => expect(api.acquirePlace).toHaveBeenCalledWith("vcu118-lab1"));
  });

  it("shows the NetBox section in the sidebar", async () => {
    const { netboxApi } = await import("../../api/netbox");
    render(wrap(<PlaceDetail />));
    expect(await screen.findByText(/No single NetBox device is named/)).toBeInTheDocument();
    expect(netboxApi.getPlace).toHaveBeenCalledWith("vcu118-lab1");
  });

  it("renders place tags as chips", async () => {
    render(wrap(<PlaceDetail />));
    expect(await screen.findByText("board-location=rackA")).toBeInTheDocument();
    expect(screen.getByText("carrier=zcu102")).toBeInTheDocument();
  });

  it("edits and saves tags", async () => {
    const { api } = await import("../../api/client");
    render(wrap(<PlaceDetail />));
    fireEvent.click(await screen.findByRole("button", { name: /edit tags/i }));
    // add a new custom tag row
    fireEvent.click(await screen.findByRole("button", { name: /add tag/i }));
    const keyInputs = screen.getAllByLabelText(/tag \d+ key/i);
    const valInputs = screen.getAllByLabelText(/tag \d+ value/i);
    fireEvent.change(keyInputs[keyInputs.length - 1], { target: { value: "owner" } });
    fireEvent.change(valInputs[valInputs.length - 1], { target: { value: "alice" } });
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() =>
      expect(api.setPlaceTags).toHaveBeenCalledWith(
        "vcu118-lab1",
        expect.objectContaining({ "board-location": "rackA", carrier: "zcu102", owner: "alice" }),
      ),
    );
  });

  it("recovers after confirm", async () => {
    const { api } = await import("../../api/client");
    // Make place owned by alice so isOwner is true
    vi.mocked(api.getPlace).mockResolvedValue({
      name: "vcu118-lab1",
      aliases: [],
      comment: "",
      tags: { "board-location": "rackA", carrier: "zcu102" },
      matches: [],
      acquired: "alice",
      acquired_resources: [],
      allowed: [],
      created: 0,
      changed: 0,
      reservation: null,
      acquired_username: "alice",
    });
    render(wrap(<PlaceDetail />));
    fireEvent.click(await screen.findByRole("button", { name: /recover/i }));
    // confirm modal: the destructive confirm button
    fireEvent.click(await screen.findByRole("button", { name: /^recover board$/i }));
    await waitFor(() => expect(api.recoverPlace).toHaveBeenCalledWith(
      "vcu118-lab1", { release: "2023_R2_P1" },
    ));
  });

  it("submits a selected custom image", async () => {
    const { api } = await import("../../api/client");
    vi.mocked(api.getPlace).mockResolvedValue({
      name: "vcu118-lab1", aliases: [], comment: "", tags: {}, matches: [], acquired: "alice",
      acquired_resources: [], allowed: [], created: 0, changed: 0, reservation: null,
      acquired_username: "alice",
    });
    render(wrap(<PlaceDetail />));
    fireEvent.click(await screen.findByRole("button", { name: /recover/i }));
    fireEvent.change(screen.getByLabelText(/image source/i), { target: { value: "image" } });
    const image = new File(["image"], "custom.img", { type: "application/octet-stream" });
    fireEvent.change(screen.getByLabelText(/custom sd image/i), { target: { files: [image] } });
    fireEvent.click(screen.getByRole("button", { name: /^recover board$/i }));
    await waitFor(() => expect(api.recoverPlace).toHaveBeenCalledWith("vcu118-lab1", { image }));
  });
});
