import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ChakraProvider } from "@chakra-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Agent from "../Agent";
import { agentApi, type AgentProposal, type AgentRun, type AgentTask } from "../../api/agent";
import theme from "../../theme";

vi.mock("../../api/agent", () => ({
  agentApi: {
    getStatus: vi.fn(),
    listTasks: vi.fn(),
    updateTask: vi.fn(),
    runTask: vi.fn(),
    listRuns: vi.fn(),
    getRun: vi.fn(),
    cancelRun: vi.fn(),
    listProposals: vi.fn(),
    approveProposal: vi.fn(),
    ignoreProposal: vi.fn(),
    resetProposal: vi.fn(),
  },
}));

const now = Date.now() / 1000;

const run: AgentRun = {
  id: 12,
  task_id: "labgrid-config",
  status: "succeeded",
  trigger: "scheduled",
  triggered_by: "schedule",
  proposal_id: null,
  created_at: now - 600,
  started_at: now - 600,
  finished_at: now - 540,
  model: "qwen3-coder-next",
  steps: 6,
  prompt_tokens: 21000,
  completion_tokens: 2400,
  summary: "Two places have matches that select nothing.",
  findings: [
    { severity: "warning", title: "board1 has a dead match", detail: "ghost-host is unknown", place: "board1" },
  ],
  error_message: null,
};

const tasks: AgentTask[] = [
  {
    id: "labgrid-config",
    title: "Labgrid configuration",
    description: "Checks places, matches, tags and reservations.",
    default_cron: "0 6 * * *",
    enabled: true,
    cron_expression: "0 6 * * *",
    last_run_at: now - 600,
    next_run_at: now + 3600,
    updated_by: "root",
    updated_at: now - 9000,
    actions: [
      { name: "delete_place_match", summary: "Delete a match that selects nothing", applies: "after approval" },
    ],
    housekeeping: [],
    last_run: run,
    active: false,
  },
  {
    id: "cleanup",
    title: "Cleanup",
    description: "Removes leftovers.",
    default_cron: "20 6 * * *",
    enabled: false,
    cron_expression: "20 6 * * *",
    last_run_at: null,
    next_run_at: null,
    updated_by: null,
    updated_at: null,
    actions: [
      { name: "clear_hold_limit_override", summary: "Clear a hold limit of a deleted place", applies: "automatically" },
      { name: "delete_place", summary: "Delete an unused place", applies: "after approval" },
    ],
    housekeeping: ["prune_events"],
    last_run: null,
    active: false,
  },
];

const proposal: AgentProposal = {
  id: 5,
  run_id: 12,
  task_id: "labgrid-config",
  action: "delete_place_match",
  args: { place: "board1", pattern: "ghost-host/board1/*" },
  title: "Delete match 'ghost-host/board1/*' from 'board1'",
  reason: "The exporter ghost-host has never been seen.",
  risk: "approval",
  status: "pending",
  created_at: now - 500,
  decided_by: null,
  decided_at: null,
  result: null,
};

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <ChakraProvider theme={theme}>
      <QueryClientProvider client={queryClient}>
        <Agent />
      </QueryClientProvider>
    </ChakraProvider>,
  );
}

describe("Agent page", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(agentApi.getStatus).mockResolvedValue({
      enabled: true,
      model: "qwen3-coder-next",
      running_run_id: null,
      queued: 0,
      pending_proposals: 1,
    });
    vi.mocked(agentApi.listTasks).mockResolvedValue(tasks);
    vi.mocked(agentApi.listRuns).mockResolvedValue({ runs: [run], total: 1 });
    vi.mocked(agentApi.listProposals).mockResolvedValue([proposal]);
    vi.mocked(agentApi.getRun).mockResolvedValue({
      ...run,
      log: [
        { id: 1, run_id: 12, ts: now - 590, kind: "tool_call", content: { name: "list_places", args: {} } },
        { id: 2, run_id: 12, ts: now - 589, kind: "tool_result", content: { name: "list_places", output: '{"places":[]}' } },
        { id: 3, run_id: 12, ts: now - 580, kind: "proposal", content: { proposal_id: 5, title: proposal.title } },
        { id: 4, run_id: 12, ts: now - 570, kind: "error", content: { message: "netbox_place_info failed: timeout" } },
      ],
    });
  });

  it("says how to switch the agent on when no model is configured", async () => {
    vi.mocked(agentApi.getStatus).mockResolvedValue({ enabled: false });
    renderPage();

    expect(await screen.findByText(/The lab agent is not enabled/)).toBeInTheDocument();
    expect(screen.getByText(/LG_AGENT_LLM_URL/)).toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(agentApi.listTasks).not.toHaveBeenCalled();
  });

  it("lists the tasks with their schedule, model and last result", async () => {
    renderPage();

    expect(await screen.findByText("Labgrid configuration")).toBeInTheDocument();
    expect(screen.getByText("Cleanup")).toBeInTheDocument();
    expect(screen.getByText(/qwen3-coder-next/)).toBeInTheDocument();
    const card = screen.getByTestId("agent-task-labgrid-config");
    expect(within(card).getByText(/1 finding/)).toBeInTheDocument();
    expect(within(screen.getByTestId("agent-task-cleanup")).getByText(/Not scheduled/)).toBeInTheDocument();
  });

  it("switches a task on", async () => {
    vi.mocked(agentApi.updateTask).mockResolvedValue({ ...tasks[1], enabled: true });
    renderPage();

    const toggle = await screen.findByRole("checkbox", { name: "Run Cleanup on its schedule" });
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(agentApi.updateTask).toHaveBeenCalledWith("cleanup", { enabled: true }),
    );
  });

  it("saves a custom schedule", async () => {
    vi.mocked(agentApi.updateTask).mockResolvedValue(tasks[1]);
    renderPage();

    const card = await screen.findByTestId("agent-task-cleanup");
    fireEvent.change(within(card).getByLabelText("Schedule for Cleanup"), {
      target: { value: "custom" },
    });
    fireEvent.change(within(card).getByLabelText("Cron expression for Cleanup"), {
      target: { value: "30 4 * * 1" },
    });
    fireEvent.click(within(card).getByRole("button", { name: "Save schedule" }));
    await waitFor(() =>
      expect(agentApi.updateTask).toHaveBeenCalledWith("cleanup", { cron_expression: "30 4 * * 1" }),
    );
  });

  it("runs a task now and reports a refusal in plain words", async () => {
    vi.mocked(agentApi.runTask).mockRejectedValue(
      new Error("task 'cleanup' is already queued or running"),
    );
    renderPage();

    const card = await screen.findByTestId("agent-task-cleanup");
    fireEvent.click(within(card).getByRole("button", { name: "Run now" }));
    await waitFor(() => expect(agentApi.runTask).toHaveBeenCalledWith("cleanup"));
    expect(
      (await screen.findAllByText("task 'cleanup' is already queued or running")).length,
    ).toBeGreaterThan(0);
  });

  it("says so when a task can only report", async () => {
    vi.mocked(agentApi.listTasks).mockResolvedValue([
      {
        ...tasks[1],
        id: "netbox-reports",
        title: "NetBox reports",
        actions: [],
        housekeeping: [],
      },
    ]);
    renderPage();

    const card = await screen.findByTestId("agent-task-netbox-reports");
    expect(within(card).getByText("Nothing. This task only reports.")).toBeInTheDocument();
  });

  it("keeps Run now available while only a verification run is active", async () => {
    vi.mocked(agentApi.listTasks).mockResolvedValue([
      // A finished run of its own, with a verification run still going: not busy.
      { ...tasks[0], active: false },
      // A run of its own queued behind something else: busy, whatever ran last.
      { ...tasks[1], active: true, last_run: { ...run, task_id: "cleanup" } },
    ]);
    renderPage();

    const verifying = await screen.findByTestId("agent-task-labgrid-config");
    expect(within(verifying).getByRole("button", { name: "Run now" })).toBeEnabled();
    const busy = screen.getByTestId("agent-task-cleanup");
    expect(within(busy).getByRole("button", { name: "Running" })).toBeDisabled();
  });

  it("reports an approval that could not be checked without losing the fix", async () => {
    vi.mocked(agentApi.approveProposal).mockRejectedValue(
      new Error("not applied, still waiting: the coordinator is not connected"),
    );
    renderPage();

    fireEvent.click(await screen.findByRole("tab", { name: /Proposed fixes/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect((await screen.findAllByText(/still waiting/)).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: "Approve" })).toBeInTheDocument();
  });

  it("shows a proposed fix with its reason and applies it on Approve", async () => {
    vi.mocked(agentApi.approveProposal).mockResolvedValue({
      ...proposal,
      status: "applied",
      result: "deleted match 'ghost-host/board1/*' from 'board1'",
    });
    renderPage();

    fireEvent.click(await screen.findByRole("tab", { name: /Proposed fixes \(1\)/ }));
    expect(await screen.findByText(proposal.title)).toBeInTheDocument();
    expect(screen.getByText("The exporter ghost-host has never been seen.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(agentApi.approveProposal).toHaveBeenCalledWith(5));
    expect(
      (await screen.findAllByText(/deleted match 'ghost-host\/board1\/\*' from 'board1'/)).length,
    ).toBeGreaterThan(0);
  });

  it("tells the admin when an approved fix was no longer applicable", async () => {
    vi.mocked(agentApi.approveProposal).mockResolvedValue({
      ...proposal,
      status: "stale",
      result: "the match now selects 1 resource",
    });
    renderPage();

    fireEvent.click(await screen.findByRole("tab", { name: /Proposed fixes/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect((await screen.findAllByText(/Nothing was changed/)).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/the match now selects 1 resource/).length).toBeGreaterThan(0);
  });

  it("ignores a proposed fix", async () => {
    vi.mocked(agentApi.ignoreProposal).mockResolvedValue({ ...proposal, status: "ignored" });
    renderPage();

    fireEvent.click(await screen.findByRole("tab", { name: /Proposed fixes/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Ignore" }));
    await waitFor(() => expect(agentApi.ignoreProposal).toHaveBeenCalledWith(5));
  });

  it("opens a run and shows its summary, findings and step log", async () => {
    renderPage();

    fireEvent.click(await screen.findByRole("tab", { name: /Runs/ }));
    fireEvent.click(await screen.findByRole("button", { name: "View run 12" }));

    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Two places have matches that select nothing.")).toBeInTheDocument();
    expect(within(dialog).getByText("board1 has a dead match")).toBeInTheDocument();
    expect(within(dialog).getAllByText(/list_places/).length).toBeGreaterThan(0);
    expect(within(dialog).getByText(/netbox_place_info failed: timeout/)).toBeInTheDocument();
    expect(agentApi.getRun).toHaveBeenCalledWith(12);
  });
});
