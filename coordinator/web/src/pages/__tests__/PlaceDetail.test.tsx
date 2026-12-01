import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import PlaceDetail from "../PlaceDetail";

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

vi.mock("../../auth/AuthContext", () => ({
  useAuth: () => ({
    user: { username: "alice", role: "user" },
    loading: false,
  }),
}));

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
  beforeEach(() => vi.clearAllMocks());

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
