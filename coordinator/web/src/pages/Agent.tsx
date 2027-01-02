import { useState } from "react";
import {
  Alert,
  AlertDescription,
  AlertIcon,
  AlertTitle,
  Badge,
  Box,
  Button,
  Code,
  Flex,
  HStack,
  Heading,
  Input,
  Modal,
  ModalBody,
  ModalCloseButton,
  ModalContent,
  ModalFooter,
  ModalHeader,
  ModalOverlay,
  Select,
  SimpleGrid,
  Spinner,
  Switch,
  Tab,
  TabList,
  TabPanel,
  TabPanels,
  Table,
  Tabs,
  Tbody,
  Td,
  Text,
  Th,
  Thead,
  Tr,
  VStack,
  useToast,
} from "@chakra-ui/react";
import type {
  AgentFinding,
  AgentLogEntry,
  AgentProposal,
  AgentRun,
  AgentTask,
  ProposalStatus,
  RunStatus,
  Severity,
} from "../api/agent";
import Panel from "../components/ui/Panel";
import { formatAge } from "../lib/formatAge";
import {
  useAgentProposals,
  useAgentRun,
  useAgentRuns,
  useAgentStatus,
  useAgentTasks,
  useCancelAgentRun,
  useDecideProposal,
  useRunAgentTask,
  useUpdateAgentTask,
} from "../hooks/useAgent";

const RUN_COLOR: Record<RunStatus, string> = {
  pending: "purple",
  running: "blue",
  succeeded: "green",
  failed: "red",
  cancelled: "orange",
};

const SEVERITY_COLOR: Record<Severity, string> = {
  info: "blue",
  warning: "orange",
  error: "red",
};

const PROPOSAL_LABEL: Record<ProposalStatus, { text: string; color: string }> = {
  pending: { text: "Waiting for approval", color: "purple" },
  approved: { text: "Being applied", color: "blue" },
  applied: { text: "Applied", color: "green" },
  auto_applied: { text: "Applied automatically", color: "green" },
  failed: { text: "Failed", color: "red" },
  stale: { text: "No longer applicable", color: "gray" },
  ignored: { text: "Ignored", color: "gray" },
};

const TRIGGER_LABEL: Record<AgentRun["trigger"], string> = {
  scheduled: "Scheduled",
  manual: "Manual",
  approval: "After approval",
};

const CRON_PRESETS = [
  { label: "Every day at 02:00", value: "0 2 * * *" },
  { label: "Every 6 hours", value: "0 */6 * * *" },
  { label: "Every Monday at 06:00", value: "0 6 * * 1" },
];

const when = (ts: number) => new Date(ts * 1000).toLocaleString();
const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
const message = (err: unknown) => (err instanceof Error ? err.message : String(err));

function duration(run: AgentRun): string {
  if (!run.started_at) return "";
  const secs = Math.max(0, Math.round((run.finished_at ?? Date.now() / 1000) - run.started_at));
  return secs < 60 ? `${secs}s` : `${Math.floor(secs / 60)}m ${secs % 60}s`;
}

function RunBadge({ status }: { status: RunStatus }) {
  return (
    <Badge colorScheme={RUN_COLOR[status]} variant="subtle">
      {status}
    </Badge>
  );
}

// --- Tasks ---

function TaskCard({ task }: { task: AgentTask }) {
  const toast = useToast();
  const update = useUpdateAgentTask();
  const runNow = useRunAgentTask();
  const known = [
    { label: `Default (${task.default_cron})`, value: task.default_cron },
    ...CRON_PRESETS.filter((p) => p.value !== task.default_cron),
  ];
  const isKnown = known.some((p) => p.value === task.cron_expression);
  const [choice, setChoice] = useState(isKnown ? task.cron_expression : "custom");
  const [custom, setCustom] = useState(task.cron_expression);
  const cron = choice === "custom" ? custom.trim() : choice;
  // Decided by the API: the check after an approved fix does not count.
  const active = task.active;

  const toggle = async () => {
    try {
      await update.mutateAsync({ id: task.id, enabled: !task.enabled });
    } catch (err) {
      toast({ title: `Could not change ${task.title}`, description: message(err), status: "error" });
    }
  };

  const saveSchedule = async () => {
    try {
      await update.mutateAsync({ id: task.id, cron_expression: cron });
      toast({ title: "Schedule saved", status: "success" });
    } catch (err) {
      toast({ title: "Schedule not saved", description: message(err), status: "error" });
    }
  };

  const start = async () => {
    try {
      const run = await runNow.mutateAsync(task.id);
      toast({ title: `${task.title} queued as run #${run.id}`, status: "info" });
    } catch (err) {
      toast({ title: `${task.title} was not started`, description: message(err), status: "error" });
    }
  };

  const last = task.last_run;
  return (
    <Panel p={5} data-testid={`agent-task-${task.id}`}>
      <VStack align="stretch" spacing={4}>
        <Flex justify="space-between" align="start" gap={4}>
          <Box>
            <Heading as="h2" size="sm" color="text.primary">
              {task.title}
            </Heading>
            <Text fontSize="sm" color="text.secondary" mt={1}>
              {task.description}
            </Text>
          </Box>
          <Switch
            aria-label={`Run ${task.title} on its schedule`}
            isChecked={task.enabled}
            onChange={toggle}
            isDisabled={update.isPending}
            colorScheme="green"
          />
        </Flex>

        <HStack spacing={2} align="end" wrap="wrap">
          <Select
            aria-label={`Schedule for ${task.title}`}
            size="sm"
            maxW="260px"
            value={choice}
            onChange={(e) => setChoice(e.target.value)}
          >
            {known.map((p) => (
              <option key={p.value} value={p.value}>
                {p.label}
              </option>
            ))}
            <option value="custom">Custom cron expression</option>
          </Select>
          {choice === "custom" && (
            <Input
              aria-label={`Cron expression for ${task.title}`}
              size="sm"
              maxW="160px"
              fontFamily="mono"
              value={custom}
              onChange={(e) => setCustom(e.target.value)}
              placeholder="0 6 * * *"
            />
          )}
          <Button
            size="sm"
            variant="outline"
            onClick={saveSchedule}
            isDisabled={!cron || cron === task.cron_expression}
            isLoading={update.isPending}
          >
            Save schedule
          </Button>
        </HStack>

        <Box fontSize="sm" color="text.secondary">
          <Text>
            {task.enabled && task.next_run_at
              ? `Next run ${when(task.next_run_at)} your time (the schedule itself is in UTC).`
              : "Not scheduled: it runs only when started by hand."}
          </Text>
          {last ? (
            <HStack spacing={2} mt={1} wrap="wrap">
              <Text>Last run #{last.id}</Text>
              <RunBadge status={last.status} />
              <Text>
                {last.finished_at ? `${formatAge(last.finished_at)} ago, ` : ""}
                {plural(last.findings.length, "finding")}
              </Text>
            </HStack>
          ) : (
            <Text mt={1}>Never run.</Text>
          )}
          {last?.error_message && (
            <Text mt={1} color="status.degraded">
              {last.error_message}
            </Text>
          )}
        </Box>

        <Box>
          <Text fontSize="xs" fontWeight="700" color="text.secondary" mb={1}>
            What it may change
          </Text>
          <VStack align="stretch" spacing={1}>
            {task.housekeeping.length > 0 && (
              <Text fontSize="xs" color="text.secondary">
                Routine pruning at the start of each run, automatically:{" "}
                {task.housekeeping.join(", ")}
              </Text>
            )}
            {task.actions.length === 0 && task.housekeeping.length === 0 && (
              <Text fontSize="xs" color="text.secondary">
                Nothing. This task only reports.
              </Text>
            )}
            {task.actions.map((a) => (
              <HStack key={a.name} spacing={2} align="start">
                <Badge
                  colorScheme={a.applies === "automatically" ? "green" : "purple"}
                  variant="subtle"
                  flexShrink={0}
                >
                  {a.applies}
                </Badge>
                <Text fontSize="xs" color="text.secondary">
                  {a.summary}
                </Text>
              </HStack>
            ))}
          </VStack>
        </Box>

        <Box>
          <Button
            size="sm"
            colorScheme="blue"
            onClick={start}
            isLoading={runNow.isPending}
            isDisabled={active}
          >
            {active ? "Running" : "Run now"}
          </Button>
        </Box>
      </VStack>
    </Panel>
  );
}

// --- Proposed fixes ---

function ProposalCard({ proposal }: { proposal: AgentProposal }) {
  const toast = useToast();
  const decide = useDecideProposal();
  const label = PROPOSAL_LABEL[proposal.status];

  const act = async (decision: "approve" | "ignore" | "reset") => {
    try {
      const after = await decide.mutateAsync({ id: proposal.id, decision });
      if (decision !== "approve") return;
      if (after.status === "applied") {
        toast({ title: "Fix applied", description: after.result ?? undefined, status: "success" });
      } else if (after.status === "stale") {
        toast({
          title: "Nothing was changed",
          description: `The fix no longer applies: ${after.result ?? "the situation has changed"}`,
          status: "warning",
          duration: 9000,
        });
      } else {
        toast({
          title: "The fix failed",
          description: after.result ?? undefined,
          status: "error",
          duration: 9000,
        });
      }
    } catch (err) {
      toast({ title: "Not done", description: message(err), status: "error" });
    }
  };

  return (
    <Panel p={4}>
      <VStack align="stretch" spacing={2}>
        <Flex justify="space-between" align="start" gap={3} wrap="wrap">
          <Text fontWeight="700" color="text.primary">
            {proposal.title}
          </Text>
          <Badge colorScheme={label.color} variant="subtle">
            {label.text}
          </Badge>
        </Flex>
        {proposal.reason && (
          <Text fontSize="sm" color="text.primary">
            {proposal.reason}
          </Text>
        )}
        <Code fontSize="xs" p={2} borderRadius="md" whiteSpace="pre-wrap" bg="surface.subtle">
          {proposal.action} {JSON.stringify(proposal.args)}
        </Code>
        <Text fontSize="xs" color="text.secondary">
          Proposed {formatAge(proposal.created_at)} ago by the {proposal.task_id} task
          {proposal.run_id ? `, run #${proposal.run_id}` : ""}
          {proposal.decided_by ? `. Decided by ${proposal.decided_by}` : ""}
          {proposal.decided_at ? ` ${formatAge(proposal.decided_at)} ago` : ""}.
        </Text>
        {proposal.result && (
          <Text fontSize="sm" color="text.secondary">
            Result: {proposal.result}
          </Text>
        )}
        {proposal.status === "pending" && (
          <HStack spacing={2}>
            <Button
              size="sm"
              colorScheme="green"
              onClick={() => act("approve")}
              isLoading={decide.isPending}
            >
              Approve
            </Button>
            <Button
              size="sm"
              variant="outline"
              onClick={() => act("ignore")}
              isDisabled={decide.isPending}
            >
              Ignore
            </Button>
          </HStack>
        )}
        {proposal.status === "ignored" && (
          <Box>
            <Button
              size="sm"
              variant="outline"
              onClick={() => act("reset")}
              isDisabled={decide.isPending}
            >
              Bring back
            </Button>
          </Box>
        )}
      </VStack>
    </Panel>
  );
}

// --- Runs ---

function Finding({ finding }: { finding: AgentFinding }) {
  return (
    <Box>
      <HStack spacing={2} align="start">
        <Badge
          colorScheme={SEVERITY_COLOR[finding.severity] ?? "gray"}
          variant="subtle"
          flexShrink={0}
        >
          {finding.severity}
        </Badge>
        <Text fontSize="sm" fontWeight="600" color="text.primary">
          {finding.title}
        </Text>
      </HStack>
      <Text fontSize="sm" color="text.secondary" mt={1}>
        {finding.detail}
      </Text>
    </Box>
  );
}

function logLine(entry: AgentLogEntry): { label: string; text: string; color?: string } {
  const c = entry.content as Record<string, any>;
  switch (entry.kind) {
    case "tool_call":
      return { label: "reads", text: `${c.name} ${JSON.stringify(c.args ?? {})}` };
    case "tool_result":
      return { label: "answer", text: `${c.name}: ${c.output ?? ""}` };
    case "finding":
      return { label: "finding", text: `${c.severity}: ${c.title}` };
    case "proposal":
      return { label: "proposes", text: `#${c.proposal_id} ${c.title ?? c.action ?? ""}` };
    case "action":
      return c.not_applied
        ? { label: "not applied", text: `${c.action}: ${c.not_applied}`, color: "status.acquired" }
        : { label: "applied", text: `${c.action}: ${c.result ?? ""}`, color: "status.free" };
    case "error":
      return { label: "error", text: String(c.message ?? ""), color: "status.degraded" };
    default:
      return { label: "model", text: String(c.text ?? "") };
  }
}

function RunModal({ runId, onClose }: { runId: number | null; onClose: () => void }) {
  const toast = useToast();
  const { data: run, isLoading } = useAgentRun(runId);
  const cancel = useCancelAgentRun();
  const active = run?.status === "pending" || run?.status === "running";

  const stop = async () => {
    if (!run) return;
    try {
      await cancel.mutateAsync(run.id);
      toast({ title: `Run #${run.id} cancelled`, status: "info" });
    } catch (err) {
      toast({ title: "Not cancelled", description: message(err), status: "error" });
    }
  };

  return (
    <Modal isOpen={runId !== null} onClose={onClose} size="4xl" scrollBehavior="inside">
      <ModalOverlay />
      <ModalContent>
        <ModalHeader>
          <HStack spacing={3}>
            <Text>Run #{runId}</Text>
            {run && <RunBadge status={run.status} />}
          </HStack>
          {run && (
            <Text fontSize="sm" fontWeight="400" color="text.secondary" mt={1}>
              {run.task_id} · {TRIGGER_LABEL[run.trigger]}
              {run.triggered_by ? ` by ${run.triggered_by}` : ""} ·{" "}
              {run.started_at ? when(run.started_at) : "not started yet"}
              {run.started_at ? ` · ${duration(run)}` : ""}
              {run.model ? ` · ${run.model}, ${plural(run.steps, "step")}` : ""}
            </Text>
          )}
        </ModalHeader>
        <ModalCloseButton />
        <ModalBody>
          {isLoading || !run ? (
            <Flex justify="center" p={8}>
              <Spinner />
            </Flex>
          ) : (
            <VStack align="stretch" spacing={5}>
              {run.error_message && (
                <Alert status="error" borderRadius="md">
                  <AlertIcon />
                  <AlertDescription>{run.error_message}</AlertDescription>
                </Alert>
              )}
              {run.summary && (
                <Box>
                  <Text fontSize="xs" fontWeight="700" color="text.secondary" mb={1}>
                    Summary
                  </Text>
                  <Text fontSize="sm" whiteSpace="pre-wrap" color="text.primary">
                    {run.summary}
                  </Text>
                </Box>
              )}
              {run.findings.length > 0 && (
                <Box>
                  <Text fontSize="xs" fontWeight="700" color="text.secondary" mb={2}>
                    Findings
                  </Text>
                  <VStack align="stretch" spacing={3}>
                    {run.findings.map((f, i) => (
                      <Finding key={i} finding={f} />
                    ))}
                  </VStack>
                </Box>
              )}
              <Box>
                <Text fontSize="xs" fontWeight="700" color="text.secondary" mb={2}>
                  Step log
                </Text>
                {run.log.length === 0 ? (
                  <Text fontSize="sm" color="text.secondary">
                    Nothing logged yet.
                  </Text>
                ) : (
                  <VStack
                    align="stretch"
                    spacing={1}
                    bg="surface.subtle"
                    borderRadius="md"
                    p={3}
                    fontFamily="mono"
                    fontSize="xs"
                  >
                    {run.log.map((entry) => {
                      const line = logLine(entry);
                      return (
                        <Flex key={entry.id} gap={3} align="start">
                          <Text color="text.secondary" flexShrink={0} w="92px" whiteSpace="nowrap">
                            {new Date(entry.ts * 1000).toLocaleTimeString()}
                          </Text>
                          <Text
                            color={line.color ?? "text.secondary"}
                            flexShrink={0}
                            w="84px"
                            fontWeight="700"
                          >
                            {line.label}
                          </Text>
                          <Text
                            color="text.primary"
                            whiteSpace="pre-wrap"
                            wordBreak="break-word"
                            noOfLines={entry.kind === "tool_result" ? 4 : undefined}
                          >
                            {line.text}
                          </Text>
                        </Flex>
                      );
                    })}
                  </VStack>
                )}
              </Box>
            </VStack>
          )}
        </ModalBody>
        <ModalFooter>
          {active && (
            <Button
              size="sm"
              colorScheme="red"
              variant="outline"
              mr={3}
              onClick={stop}
              isLoading={cancel.isPending}
            >
              Cancel run
            </Button>
          )}
          <Button size="sm" onClick={onClose}>
            Close
          </Button>
        </ModalFooter>
      </ModalContent>
    </Modal>
  );
}

// --- Page ---

const PROPOSAL_FILTERS: { label: string; value: ProposalStatus | "all" }[] = [
  { label: "Waiting for approval", value: "pending" },
  { label: "Applied", value: "applied" },
  { label: "Applied automatically", value: "auto_applied" },
  { label: "Ignored", value: "ignored" },
  { label: "No longer applicable", value: "stale" },
  { label: "Failed", value: "failed" },
  { label: "All", value: "all" },
];

export default function Agent() {
  const { data: status, isLoading: statusLoading, error: statusError } = useAgentStatus();
  const on = status?.enabled === true;
  const [filter, setFilter] = useState<ProposalStatus | "all">("pending");
  const [openRun, setOpenRun] = useState<number | null>(null);

  const { data: tasks = [], isLoading: tasksLoading } = useAgentTasks(on);
  const { data: runPage } = useAgentRuns(on);
  const { data: proposals = [], isLoading: proposalsLoading } = useAgentProposals(
    on,
    filter === "all" ? undefined : filter,
  );
  const runs = runPage?.runs ?? [];
  const pending = status?.enabled ? status.pending_proposals : 0;

  return (
    <VStack align="stretch" spacing={6} p={{ base: 4, md: 8 }}>
      <Flex justify="space-between" align="center" wrap="wrap" gap={4}>
        <Box>
          <Heading as="h1" size="lg" color="text.primary">
            Lab agent
          </Heading>
          <Text fontSize="sm" color="text.secondary">
            A local model checks the lab's configuration and cleans up leftovers. It only reads;
            anything it wants to change waits here for an admin, except low-risk cleanup.
          </Text>
        </Box>
        {status?.enabled && (
          <HStack spacing={2}>
            <Badge colorScheme={status.running_run_id ? "blue" : "gray"} variant="subtle">
              {status.running_run_id ? `Running #${status.running_run_id}` : "Idle"}
            </Badge>
            {status.queued > 0 && (
              <Badge colorScheme="purple" variant="subtle">
                {status.queued} queued
              </Badge>
            )}
            <Text fontSize="xs" color="text.secondary">
              Model {status.model}
            </Text>
          </HStack>
        )}
      </Flex>

      {statusLoading && (
        <Flex justify="center" p={8}>
          <Spinner />
        </Flex>
      )}

      {statusError && (
        <Alert status="error" borderRadius="md">
          <AlertIcon />
          <AlertDescription>Could not read the agent's status: {message(statusError)}</AlertDescription>
        </Alert>
      )}

      {status && !status.enabled && (
        <Alert status="info" borderRadius="md" alignItems="start">
          <AlertIcon />
          <Box>
            <AlertTitle>The lab agent is not enabled</AlertTitle>
            <AlertDescription fontSize="sm">
              Set <Code>LG_AGENT_LLM_URL</Code> and <Code>LG_AGENT_LLM_MODEL</Code> for the API
              container to an OpenAI-compatible endpoint with tool calling, then restart it. Every
              task starts switched off.
            </AlertDescription>
          </Box>
        </Alert>
      )}

      {on && (
        <Tabs variant="enclosed" colorScheme="blue">
          <TabList>
            <Tab fontWeight="600">Tasks ({tasks.length})</Tab>
            <Tab fontWeight="600">Proposed fixes ({pending})</Tab>
            <Tab fontWeight="600">Runs ({runPage?.total ?? 0})</Tab>
          </TabList>

          <TabPanels>
            <TabPanel px={0}>
              {tasksLoading ? (
                <Flex justify="center" p={8}>
                  <Spinner />
                </Flex>
              ) : (
                <SimpleGrid columns={{ base: 1, xl: 3 }} spacing={4}>
                  {tasks.map((task) => (
                    <TaskCard key={`${task.id}:${task.cron_expression}`} task={task} />
                  ))}
                </SimpleGrid>
              )}
            </TabPanel>

            <TabPanel px={0}>
              <VStack align="stretch" spacing={4}>
                <Select
                  aria-label="Show proposed fixes"
                  size="sm"
                  maxW="260px"
                  value={filter}
                  onChange={(e) => setFilter(e.target.value as ProposalStatus | "all")}
                >
                  {PROPOSAL_FILTERS.map((f) => (
                    <option key={f.value} value={f.value}>
                      {f.label}
                    </option>
                  ))}
                </Select>
                {proposalsLoading ? (
                  <Flex justify="center" p={8}>
                    <Spinner />
                  </Flex>
                ) : proposals.length === 0 ? (
                  <Panel p={6}>
                    <Text fontSize="sm" color="text.secondary">
                      {filter === "pending"
                        ? "Nothing is waiting for approval."
                        : "No fixes with this status."}
                    </Text>
                  </Panel>
                ) : (
                  proposals.map((p) => <ProposalCard key={p.id} proposal={p} />)
                )}
              </VStack>
            </TabPanel>

            <TabPanel px={0}>
              <Panel overflowX="auto">
                {runs.length === 0 ? (
                  <Text p={6} fontSize="sm" color="text.secondary">
                    No runs yet. Start a task from the Tasks tab.
                  </Text>
                ) : (
                  <Table size="sm">
                    <Thead>
                      <Tr>
                        <Th>Run</Th>
                        <Th>Task</Th>
                        <Th>Started by</Th>
                        <Th>Status</Th>
                        <Th>Started</Th>
                        <Th>Took</Th>
                        <Th>Findings</Th>
                        <Th>Result</Th>
                        <Th />
                      </Tr>
                    </Thead>
                    <Tbody>
                      {runs.map((r) => (
                        <Tr key={r.id}>
                          <Td fontFamily="mono">#{r.id}</Td>
                          <Td>{r.task_id}</Td>
                          <Td fontSize="xs">
                            {TRIGGER_LABEL[r.trigger]}
                            {r.triggered_by && r.trigger !== "scheduled" ? ` (${r.triggered_by})` : ""}
                          </Td>
                          <Td>
                            <RunBadge status={r.status} />
                          </Td>
                          <Td fontSize="xs">{when(r.started_at ?? r.created_at)}</Td>
                          <Td fontSize="xs">{duration(r)}</Td>
                          <Td>{r.findings.length}</Td>
                          <Td fontSize="xs" maxW="380px">
                            <Text noOfLines={2} color={r.error_message ? "status.degraded" : undefined}>
                              {r.error_message ?? r.summary ?? ""}
                            </Text>
                          </Td>
                          <Td textAlign="right">
                            <Button
                              size="xs"
                              variant="outline"
                              aria-label={`View run ${r.id}`}
                              onClick={() => setOpenRun(r.id)}
                            >
                              View
                            </Button>
                          </Td>
                        </Tr>
                      ))}
                    </Tbody>
                  </Table>
                )}
              </Panel>
            </TabPanel>
          </TabPanels>
        </Tabs>
      )}

      <RunModal runId={openRun} onClose={() => setOpenRun(null)} />
    </VStack>
  );
}
