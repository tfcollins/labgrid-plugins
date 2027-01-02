import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { agentApi, type ProposalStatus } from "../api/agent";

const KEYS = ["agent-status", "agent-tasks", "agent-runs", "agent-run", "agent-proposals"];

function useRefreshAll() {
  const queryClient = useQueryClient();
  return () => {
    for (const key of KEYS) queryClient.invalidateQueries({ queryKey: [key] });
  };
}

export function useAgentStatus() {
  return useQuery({
    queryKey: ["agent-status"],
    queryFn: () => agentApi.getStatus(),
    refetchInterval: 5_000,
  });
}

export function useAgentTasks(enabled: boolean) {
  return useQuery({
    queryKey: ["agent-tasks"],
    queryFn: () => agentApi.listTasks(),
    enabled,
    refetchInterval: 5_000,
  });
}

export function useAgentRuns(enabled: boolean) {
  return useQuery({
    queryKey: ["agent-runs"],
    queryFn: () => agentApi.listRuns({ limit: 50 }),
    enabled,
    refetchInterval: 5_000,
  });
}

/** One run with its whole step log; polled while the run is active. */
export function useAgentRun(runId: number | null) {
  return useQuery({
    queryKey: ["agent-run", runId],
    queryFn: () => (runId !== null ? agentApi.getRun(runId) : null),
    enabled: runId !== null,
    refetchInterval: (query) => {
      const data = query.state.data;
      return data && (data.status === "pending" || data.status === "running") ? 1_500 : false;
    },
  });
}

export function useAgentProposals(enabled: boolean, status?: ProposalStatus) {
  return useQuery({
    queryKey: ["agent-proposals", status ?? "all"],
    queryFn: () => agentApi.listProposals(status),
    enabled,
    refetchInterval: 5_000,
  });
}

export function useUpdateAgentTask() {
  const refresh = useRefreshAll();
  return useMutation({
    mutationFn: ({ id, ...input }: { id: string; enabled?: boolean; cron_expression?: string }) =>
      agentApi.updateTask(id, input),
    onSuccess: refresh,
  });
}

export function useRunAgentTask() {
  const refresh = useRefreshAll();
  return useMutation({ mutationFn: (id: string) => agentApi.runTask(id), onSuccess: refresh });
}

export function useCancelAgentRun() {
  const refresh = useRefreshAll();
  return useMutation({ mutationFn: (id: number) => agentApi.cancelRun(id), onSuccess: refresh });
}

export function useDecideProposal() {
  const refresh = useRefreshAll();
  return useMutation({
    mutationFn: ({ id, decision }: { id: number; decision: "approve" | "ignore" | "reset" }) =>
      decision === "approve"
        ? agentApi.approveProposal(id)
        : decision === "ignore"
          ? agentApi.ignoreProposal(id)
          : agentApi.resetProposal(id),
    // A refused or failed approval still changed the proposal's state.
    onSettled: refresh,
  });
}
