const API_BASE = import.meta.env.VITE_API_URL || "/api";

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    credentials: "include",
  });

  if (!response.ok) {
    const text = await response.text();
    let message = `${response.status}: ${text}`;
    try {
      const detail = JSON.parse(text).detail;
      if (typeof detail === "string") message = detail;
    } catch {
      // not JSON: keep the status and body
    }
    throw new Error(message);
  }

  return response.json();
}

export type AgentStatus =
  | { enabled: false }
  | {
      enabled: true;
      model: string;
      running_run_id: number | null;
      queued: number;
      pending_proposals: number;
    };

export type RunStatus = "pending" | "running" | "succeeded" | "failed" | "cancelled";
export type RunTrigger = "scheduled" | "manual" | "approval";
export type Severity = "info" | "warning" | "error";

export interface AgentFinding {
  severity: Severity;
  title: string;
  detail: string;
  place?: string | null;
}

export interface AgentRun {
  id: number;
  task_id: string;
  status: RunStatus;
  trigger: RunTrigger;
  triggered_by: string | null;
  proposal_id: number | null;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  model: string | null;
  steps: number;
  prompt_tokens: number;
  completion_tokens: number;
  summary: string | null;
  findings: AgentFinding[];
  error_message: string | null;
}

export type LogKind =
  | "model"
  | "tool_call"
  | "tool_result"
  | "finding"
  | "proposal"
  | "action"
  | "error";

export interface AgentLogEntry {
  id: number;
  run_id: number;
  ts: number;
  kind: LogKind;
  content: Record<string, unknown>;
}

export interface AgentRunDetail extends AgentRun {
  log: AgentLogEntry[];
}

export interface AgentTaskAction {
  name: string;
  summary: string;
  applies: "automatically" | "after approval";
}

export interface AgentTask {
  id: string;
  title: string;
  description: string;
  default_cron: string;
  enabled: boolean;
  cron_expression: string;
  last_run_at: number | null;
  next_run_at: number | null;
  updated_by: string | null;
  updated_at: number | null;
  actions: AgentTaskAction[];
  housekeeping: string[];
  /** The task's newest run of its own (not the check after an approved fix). */
  last_run: AgentRun | null;
  /** A run of this task is waiting or running; starting another is refused. */
  active: boolean;
}

export type ProposalStatus =
  | "pending"
  | "approved"
  | "applied"
  | "failed"
  | "stale"
  | "ignored"
  | "auto_applied";

export interface AgentProposal {
  id: number;
  run_id: number | null;
  task_id: string;
  action: string;
  args: Record<string, unknown>;
  title: string;
  reason: string | null;
  risk: "safe" | "approval";
  status: ProposalStatus;
  created_at: number;
  decided_by: string | null;
  decided_at: number | null;
  result: string | null;
}

const post = { method: "POST" };

export const agentApi = {
  getStatus(): Promise<AgentStatus> {
    return request<AgentStatus>("/agent/status");
  },

  listTasks(): Promise<AgentTask[]> {
    return request<AgentTask[]>("/agent/tasks");
  },

  updateTask(
    taskId: string,
    input: { enabled?: boolean; cron_expression?: string },
  ): Promise<AgentTask> {
    return request<AgentTask>(`/agent/tasks/${encodeURIComponent(taskId)}`, {
      method: "PUT",
      body: JSON.stringify(input),
    });
  },

  runTask(taskId: string): Promise<AgentRun> {
    return request<AgentRun>(`/agent/tasks/${encodeURIComponent(taskId)}/run`, post);
  },

  listRuns(
    filters: { task_id?: string; limit?: number; offset?: number } = {},
  ): Promise<{ runs: AgentRun[]; total: number }> {
    const params = new URLSearchParams();
    if (filters.task_id) params.set("task_id", filters.task_id);
    if (filters.limit) params.set("limit", String(filters.limit));
    if (filters.offset) params.set("offset", String(filters.offset));
    const query = params.toString();
    return request(`/agent/runs${query ? `?${query}` : ""}`);
  },

  getRun(runId: number, after = 0): Promise<AgentRunDetail> {
    return request<AgentRunDetail>(`/agent/runs/${runId}${after ? `?after=${after}` : ""}`);
  },

  cancelRun(runId: number): Promise<AgentRun> {
    return request<AgentRun>(`/agent/runs/${runId}/cancel`, post);
  },

  listProposals(status?: ProposalStatus): Promise<AgentProposal[]> {
    return request<AgentProposal[]>(`/agent/proposals${status ? `?status=${status}` : ""}`);
  },

  approveProposal(id: number): Promise<AgentProposal> {
    return request<AgentProposal>(`/agent/proposals/${id}/approve`, post);
  },

  ignoreProposal(id: number): Promise<AgentProposal> {
    return request<AgentProposal>(`/agent/proposals/${id}/ignore`, post);
  },

  resetProposal(id: number): Promise<AgentProposal> {
    return request<AgentProposal>(`/agent/proposals/${id}/reset`, post);
  },
};
