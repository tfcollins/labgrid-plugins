import { afterEach, describe, expect, it, vi } from "vitest";
import { agentApi } from "../agent";

const ok = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

describe("agentApi", () => {
  afterEach(() => vi.restoreAllMocks());

  it("reads the status", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(ok({ enabled: false }));
    expect(await agentApi.getStatus()).toEqual({ enabled: false });
    expect(fetchMock).toHaveBeenCalledWith("/api/agent/status", expect.any(Object));
  });

  it("switches a task on with a new schedule", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(ok({ id: "cleanup" }));
    await agentApi.updateTask("cleanup", { enabled: true, cron_expression: "0 3 * * *" });
    expect(fetchMock).toHaveBeenCalledWith("/api/agent/tasks/cleanup", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      body: JSON.stringify({ enabled: true, cron_expression: "0 3 * * *" }),
    });
  });

  it("starts a task now", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(ok({ id: 7 }, 202));
    expect((await agentApi.runTask("labgrid-config")).id).toBe(7);
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/agent/tasks/labgrid-config/run",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("lists runs and reads one run's log incrementally", async () => {
    const fetchMock = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation(async () => ok({ runs: [], total: 0, log: [] }));
    await agentApi.listRuns({ limit: 50 });
    await agentApi.getRun(3, 12);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/agent/runs?limit=50");
    expect(fetchMock.mock.calls[1][0]).toBe("/api/agent/runs/3?after=12");
  });

  it("lists proposals by status and decides them", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async () => ok([]));
    await agentApi.listProposals("pending");
    await agentApi.listProposals();
    await agentApi.approveProposal(4);
    await agentApi.ignoreProposal(5);
    await agentApi.resetProposal(6);
    expect(fetchMock.mock.calls.map((c) => c[0])).toEqual([
      "/api/agent/proposals?status=pending",
      "/api/agent/proposals",
      "/api/agent/proposals/4/approve",
      "/api/agent/proposals/5/ignore",
      "/api/agent/proposals/6/reset",
    ]);
    expect(fetchMock.mock.calls[2][1]).toEqual(expect.objectContaining({ method: "POST" }));
  });

  it("turns an API error into its plain message", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ detail: "task 'cleanup' is already queued or running" }), {
        status: 409,
      }),
    );
    await expect(agentApi.runTask("cleanup")).rejects.toThrow(
      "task 'cleanup' is already queued or running",
    );
  });
});
