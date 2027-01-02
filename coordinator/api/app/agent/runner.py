"""Runs the agent's tasks: the model loop, the run queue, and applying approved fixes.

The model only ever reads. A fix reaches the lab in one of two ways, both
through :func:`actions.run_action`, which re-checks the fix's precondition:

* the cleanup task applies a ``safe`` action at once;
* an admin approves a stored proposal, and exactly that stored action runs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .actions import (
    ACTIONS,
    ActionError,
    ActionRefused,
    ActionUnavailable,
    prepare_action,
    run_action,
)
from .context import AgentContext
from .llm import LLMError
from .store import AgentRun, AgentStore, Proposal, fingerprint
from .tasks import READ_TOOLS, TASKS, TaskDef
from .tools import call_tool, render, tool_specs

logger = logging.getLogger(__name__)

SEVERITIES = ("info", "warning", "error")
# Characters of one tool answer kept in the run log (the model gets all of it).
LOG_OUTPUT_LIMIT = 4000
AGENT_ACTOR = "agent"

BASE_PROMPT = """\
You are the lab agent of a labgrid coordinator dashboard. The lab's boards are shared by
people and by CI, so a wrong change interrupts somebody's work.

How you work:
- You can only read. Look with the tools before you conclude anything; never assume what
  a place, exporter or setting looks like.
- Record every problem with report_finding, one call per problem.
{changes}- Times are Unix seconds unless a tool gives them as dates; "now" is given in the tool
  answers that need it.
- When you are done, answer with a short summary for the admin (no tool call): what you
  checked and what you found, and anything you proposed or cleaned. Plain text only: no
  Markdown, no asterisks, no backticks, no headings. Start with the result, not with a title.
"""

CAN_PROPOSE = """\
- To change something, call propose_fix with one of the actions listed below. Propose a
  fix only when the data you read supports it and the action fits exactly. Each proposal
  is checked against the live lab immediately and its answer tells you what happened.
- If a fix is refused, do not retry it with different arguments unless you have read new
  data that justifies them. If a fix is already waiting or was ignored by an admin, leave it.
"""
REPORT_ONLY = """\
- This task cannot change anything and cannot propose a fix. Report what you find.
"""

VERIFY_PROMPT = """\
You are the lab agent of a labgrid coordinator dashboard. An admin approved a fix you
proposed earlier and the dashboard has applied it. Using the read tools, check that the
lab is now in the state the fix was meant to produce. You cannot propose anything in this
run. If something is wrong, record it with report_finding. Finish with a short summary
(two to four sentences, plain text without Markdown) of what was changed and whether it
took effect.
"""


class ProposalStateError(Exception):
    """The proposal is not in a state that allows what was asked (already decided, ...)."""


class ProposalUnavailable(Exception):
    """The fix could not be checked right now; it was not applied and is still waiting."""


# More fixes than an admin will read carefully; a run that wants more is off the rails.
MAX_PROPOSALS_PER_RUN = 20
INTERRUPTED = (
    "interrupted before the result was recorded; it may or may not have been applied, check the lab"
)


class _RunFailed(Exception):
    """Ends a run as failed with a message for the admin."""


@dataclass
class _RunState:
    findings: list[dict] = field(default_factory=list)
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    proposals: int = 0
    applied: int = 0


def _actions_text(task: TaskDef) -> str:
    if not task.actions:
        return "This task has no actions: report findings only."
    lines = ["Actions you may propose in this task:"]
    for name in task.actions:
        action = ACTIONS[name]
        how = (
            "applied at once"
            if action.risk == "safe" and task.auto_apply_safe
            else "waits for an admin's approval"
        )
        schema = json.dumps(action.schema().get("properties", {}), separators=(",", ":"))
        lines.append(f"- {name} ({how}): {action.summary} Arguments: {schema}")
    return "\n".join(lines)


def system_prompt(task: TaskDef) -> str:
    base = BASE_PROMPT.format(changes=CAN_PROPOSE if "propose_fix" in task.tools else REPORT_ONLY)
    return f"{base}\nYour task: {task.title}\n{task.instructions}\n{_actions_text(task)}\n"


def _plain(text: str) -> str:
    """Drop the Markdown markers a model adds despite being asked for plain text.

    Only markers that cannot be part of lab data are touched: a place match such
    as ``exp1/board1/*`` keeps its asterisk.
    """
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = text.replace("`", "")
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", text)
    return re.sub(r"(?m)^(\s*)\*\s+", r"\1- ", text)


def _clip(text: str) -> str:
    return text if len(text) <= LOG_OUTPUT_LIMIT else text[:LOG_OUTPUT_LIMIT] + "... [cut]"


class AgentRunner:
    def __init__(
        self,
        store: AgentStore,
        llm: Any,
        ctx: AgentContext,
        *,
        max_steps: int = 30,
        run_timeout: float = 900.0,
        verify_steps: int = 8,
    ):
        self.store = store
        self.llm = llm
        self.ctx = ctx
        self.max_steps = max_steps
        self.run_timeout = run_timeout
        self.verify_steps = verify_steps
        self._queue: asyncio.Queue[int] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._current_id: int | None = None
        self._current_task: asyncio.Task | None = None
        self._cancel_requested: set[int] = set()
        self._recording: set[int] = set()  # runs whose outcome is being written
        self._stopping = False

    # --- Queue ---

    def start(self) -> None:
        if self._worker is None:
            self._stopping = False
            self._worker = asyncio.create_task(self._work())
            logger.info("Agent runner started (model %s).", getattr(self.llm, "model", "?"))

    async def stop(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            self._stopping = True
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass

    async def _work(self) -> None:
        while True:
            run_id = await self._queue.get()
            self._current_id = run_id
            self._current_task = asyncio.create_task(self.execute(run_id))
            task = self._current_task
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if self._worker_stopping(task):
                    # Swallowing this would leave stop() waiting for ever, also
                    # when the run finished in this same turn of the loop.
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                # Only the run was cancelled, before its first step: its own
                # handler never ran, so the run is closed here.
                try:
                    await self._close_cancelled(run_id)
                except Exception:
                    # The run stays open and can be cancelled again; the worker goes on.
                    logger.exception("could not close cancelled agent run %s", run_id)
            except Exception:
                logger.exception("agent run %s crashed outside execute()", run_id)
            finally:
                self._current_id = None
                self._current_task = None
                self._queue.task_done()

    @staticmethod
    def _worker_cancelling() -> bool | None:
        """Whether the worker task itself was asked to stop; None where Python cannot tell."""
        cancelling = getattr(asyncio.current_task(), "cancelling", None)  # Python 3.11+
        return None if cancelling is None else cancelling() > 0

    def _worker_stopping(self, run_task: asyncio.Task) -> bool:
        if self._stopping:
            return True
        cancelling = self._worker_cancelling()
        # Python 3.10: a cancellation that arrives while the run is still going
        # can only be meant for the worker.
        return (not run_task.done()) if cancelling is None else cancelling

    async def _close_cancelled(self, run_id: int) -> None:
        """Close a run whose task was cancelled before it could record that itself."""
        by_admin = run_id in self._cancel_requested
        try:
            # A repeated cancel is not passed on while the run is still in
            # _cancel_requested, so this write is not cut short by one.
            await asyncio.shield(
                self.store.finish_run(
                    run_id,
                    status="cancelled",
                    error_message="cancelled by an admin"
                    if by_admin
                    else "stopped: the API is shutting down",
                )
            )
        finally:
            self._cancel_requested.discard(run_id)

    async def wait_idle(self) -> None:
        """Until every queued run has finished (for tests and orderly shutdown)."""
        await self._queue.join()

    def status(self) -> dict:
        return {"running_run_id": self._current_id, "queued": self._queue.qsize()}

    async def enqueue(self, task_id: str, *, trigger: str, triggered_by: str | None) -> AgentRun:
        if task_id not in TASKS:
            raise LookupError(f"unknown task '{task_id}'")
        run = await self.store.create_run(task_id, trigger=trigger, triggered_by=triggered_by)
        self._queue.put_nowait(run.id)
        return run

    async def cancel(self, run_id: int) -> bool:
        """Stop a waiting or running run. False when it had already finished."""
        if self._current_id == run_id and self._current_task is not None:
            if run_id in self._recording:
                # Its outcome is already being written. Cancelling the task now
                # would cut that write short and leave the run open for good.
                return run_id in self._cancel_requested
            if run_id not in self._cancel_requested:
                self._cancel_requested.add(run_id)
                self._current_task.cancel()
            return True
        run = await self.store.get_run(run_id)
        if run is None or run.status not in ("pending", "running"):
            return False
        # Pending: it has not started. Running without being the worker's
        # current run: nothing will ever finish it, so close it here.
        why = "cancelled before it started" if run.status == "pending" else "cancelled"
        return await self.store.finish_run(run_id, status="cancelled", error_message=why)

    # --- One run ---

    async def execute(self, run_id: int) -> None:
        """Run one queued run from start to finish. Never raises except on cancellation."""
        try:
            run = await self.store.get_run(run_id)
            if run is None or not await self.store.start_run(run_id, model=self.llm.model):
                return  # cancelled while it waited, or not ours to run
        except asyncio.CancelledError:
            # Cancelled before the run had really begun: close it all the same.
            by_admin = run_id in self._cancel_requested
            await self._close_cancelled(run_id)
            if by_admin:
                return
            raise
        state = _RunState()
        status, summary, error = "failed", None, None
        try:
            summary = await asyncio.wait_for(self._run(run, state), self.run_timeout)
            status = "succeeded"
        except asyncio.TimeoutError:
            error = f"the run took longer than {self.run_timeout:.0f}s and was stopped"
        except asyncio.CancelledError:
            by_admin = run_id in self._cancel_requested
            error = "cancelled by an admin" if by_admin else "stopped: the API is shutting down"
            await self._record(run, state, "cancelled", None, error)
            if by_admin:
                return
            raise
        except (_RunFailed, LLMError) as e:
            error = str(e)
        except Exception as e:
            logger.exception("agent run %s (%s) failed", run_id, run.task_id)
            error = f"internal error: {type(e).__name__}: {e}"
        await self._record(run, state, status, summary, error)

    async def _record(
        self, run: AgentRun, state: _RunState, status: str, summary: str | None, error: str | None
    ) -> None:
        """Write a run's outcome so that a cancel arriving meanwhile cannot cut it short."""
        self._recording.add(run.id)
        try:
            await asyncio.shield(self._finish(run, state, status, summary, error))
        finally:
            self._recording.discard(run.id)
            self._cancel_requested.discard(run.id)

    async def _finish(
        self, run: AgentRun, state: _RunState, status: str, summary: str | None, error: str | None
    ) -> None:
        if error:
            await self.store.append_log(run.id, "error", {"message": error})
        await self.store.finish_run(
            run.id,
            status=status,
            summary=summary,
            error_message=error,
            steps=state.steps,
            prompt_tokens=state.prompt_tokens,
            completion_tokens=state.completion_tokens,
            findings=state.findings,
        )
        detail = (
            f"{run.task_id} ({run.trigger}): {status}, {len(state.findings)} findings, "
            f"{state.proposals} proposed, {state.applied} applied"
        )
        logger.info("Agent run %s finished: %s%s", run.id, detail, f" - {error}" if error else "")
        # The Event Log is readable without signing in. An error can name the
        # model endpoint or quote its answer, so the event only points to the
        # run, whose log is for admins.
        await self.ctx.recorder.record_event(
            "agent_run_finished", user=run.triggered_by, details=f"run #{run.id}, {detail}"
        )

    async def _run(self, run: AgentRun, state: _RunState) -> str:
        if run.trigger == "approval":
            return await self._run_verification(run, state)
        task = TASKS.get(run.task_id)
        if task is None:
            raise _RunFailed(f"unknown task '{run.task_id}'")
        if not self.ctx.client.connected:
            # An empty cache would make every place look deleted.
            raise _RunFailed("the coordinator is not connected; the task was not run")

        netbox = self.ctx.netbox
        if task.requires_netbox and (netbox is None or not netbox.is_configured):
            # Nothing to read, so the model is not asked at all.
            return (
                "NetBox is not configured for this dashboard (LG_NETBOX_URL and "
                "LG_NETBOX_TOKEN), so there are no reports to read. Nothing was checked."
            )

        housekeeping = await self._housekeeping(run, task, state)
        opening = f"Run the task now. The current time is {time.time():.0f} (Unix seconds)."
        if housekeeping:
            opening += "\nHousekeeping the dashboard already did in this run:\n" + "\n".join(
                f"- {line}" for line in housekeeping
            )
        messages = [
            {"role": "system", "content": system_prompt(task)},
            {"role": "user", "content": opening},
        ]
        return await self._converse(run, state, messages, task.tools, task, self.max_steps)

    async def _housekeeping(self, run: AgentRun, task: TaskDef, state: _RunState) -> list[str]:
        lines = []
        for name in task.housekeeping:
            try:
                result = await run_action(self.ctx, name, {}, actor=AGENT_ACTOR)
            except ActionRefused as e:
                lines.append(f"{name}: skipped ({e})")
                continue
            except Exception as e:
                logger.exception("agent housekeeping %s failed", name)
                await self.store.append_log(run.id, "error", {"message": f"{name} failed: {e}"})
                lines.append(f"{name}: failed ({e})")
                continue
            state.applied += 1
            await self.store.append_log(
                run.id, "action", {"action": name, "args": {}, "result": result, "auto": True}
            )
            lines.append(f"{name}: {result}")
        return lines

    async def _converse(
        self,
        run: AgentRun,
        state: _RunState,
        messages: list[dict],
        tools: tuple[str, ...],
        task: TaskDef | None,
        max_steps: int,
    ) -> str:
        specs = tool_specs(tools)
        for _ in range(max_steps):
            reply = await self.llm.chat(messages, specs)
            state.steps += 1
            state.prompt_tokens += reply.prompt_tokens
            state.completion_tokens += reply.completion_tokens
            if not reply.tool_calls:
                text = _plain(reply.content or "").strip()
                text = text or "(the model finished without a summary)"
                await self.store.append_log(run.id, "model", {"text": text})
                return text
            if reply.content and reply.content.strip():
                await self.store.append_log(run.id, "model", {"text": reply.content.strip()})
            messages.append(reply.message)
            for call in reply.tool_calls:
                answer = await self._answer(run, state, call, tools, task)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": answer})
        raise _RunFailed(f"stopped after {max_steps} steps without a final answer")

    async def _answer(
        self, run: AgentRun, state: _RunState, call, tools: tuple[str, ...], task: TaskDef | None
    ) -> str:
        await self.store.append_log(
            run.id, "tool_call", {"name": call.name, "args": call.arguments}
        )
        if call.error:
            answer = render({"error": call.error})
        elif call.name not in tools:
            answer = render({"error": f"tool '{call.name}' is not available in this task"})
        elif call.name == "report_finding":
            return await self._report_finding(run, state, call.arguments)
        elif call.name == "propose_fix":
            assert task is not None
            answer = render(await self._propose_fix(run, state, task, call.arguments))
        else:
            answer = await call_tool(self.ctx, call.name, call.arguments)
        await self.store.append_log(
            run.id, "tool_result", {"name": call.name, "output": _clip(answer)}
        )
        return answer

    async def _report_finding(self, run: AgentRun, state: _RunState, args: dict) -> str:
        severity = args.get("severity")
        title = str(args.get("title") or "").strip()
        if severity not in SEVERITIES or not title:
            answer = render(
                {"error": "a finding needs a severity (info, warning or error) and a title"}
            )
            await self.store.append_log(
                run.id, "tool_result", {"name": "report_finding", "output": answer}
            )
            return answer
        finding = {
            "severity": severity,
            "title": title[:300],
            "detail": str(args.get("detail") or "").strip()[:4000],
            "place": (str(args["place"]).strip() or None) if args.get("place") else None,
        }
        state.findings.append(finding)
        await self.store.append_log(run.id, "finding", finding)
        return render({"status": "recorded"})

    async def _propose_fix(
        self, run: AgentRun, state: _RunState, task: TaskDef, args: dict
    ) -> dict:
        name = str(args.get("action") or "")
        raw = args.get("args")
        raw = raw if isinstance(raw, dict) else {}
        reason = str(args.get("reason") or "").strip()[:2000] or None
        if name not in task.actions:
            return {
                "error": f"action '{name}' is not available in this task; "
                f"available: {', '.join(task.actions) or 'none'}"
            }
        if state.proposals + state.applied >= MAX_PROPOSALS_PER_RUN:
            return {
                "error": f"no more fixes in this run: {MAX_PROPOSALS_PER_RUN} were already "
                "proposed. Record what is left with report_finding and finish."
            }
        try:
            # What is stored, compared and later applied is the validated form,
            # so "gone" and " gone " are one fix and an ignored one stays ignored.
            title, raw = await prepare_action(self.ctx, name, raw)
        except ActionError as e:
            return {"error": str(e)}
        except ActionRefused as e:
            return {"status": "refused", "reason": str(e)}

        action = ACTIONS[name]
        open_one = await self.store.find_open_proposal(fingerprint(name, raw))
        if open_one is not None and open_one.status == "ignored":
            return {"status": "ignored by an admin", "proposal_id": open_one.id}

        if action.risk == "safe" and task.auto_apply_safe:
            return await self._auto_apply(run, state, task, name, raw, title, reason, open_one)

        proposal, created = await self.store.create_proposal(
            run_id=run.id,
            task_id=task.id,
            action=name,
            args=raw,
            title=title,
            reason=reason,
            risk=action.risk,
        )
        if not created:
            return {"status": "already waiting for approval", "proposal_id": proposal.id}
        state.proposals += 1
        await self.store.append_log(
            run.id,
            "proposal",
            {"proposal_id": proposal.id, "action": name, "args": raw, "title": title},
        )
        return {"status": "waiting for approval", "proposal_id": proposal.id, "fix": title}

    async def _auto_apply(
        self,
        run: AgentRun,
        state: _RunState,
        task: TaskDef,
        name: str,
        raw: dict,
        title: str,
        reason: str | None,
        open_one: Proposal | None,
    ) -> dict:
        try:
            result = await run_action(self.ctx, name, raw, actor=AGENT_ACTOR)
        except ActionRefused as e:
            return {"status": "refused", "reason": str(e)}
        except Exception as e:
            logger.exception("agent auto-apply of %s failed", name)
            await self.store.append_log(run.id, "error", {"message": f"{name} failed: {e}"})
            return {"error": f"{name} failed: {e}"}
        state.applied += 1
        if open_one is not None:
            # The same fix was waiting for approval from another task.
            await self.store.set_proposal_status(
                open_one.id, "auto_applied", expect=("pending",), result=result
            )
        else:
            await self.store.create_proposal(
                run_id=run.id,
                task_id=task.id,
                action=name,
                args=raw,
                title=title,
                reason=reason,
                risk="safe",
                status="auto_applied",
                result=result,
            )
        await self.store.append_log(
            run.id, "action", {"action": name, "args": raw, "result": result, "auto": True}
        )
        return {"status": "applied", "result": result}

    # --- Approval ---

    async def _proposal(self, proposal_id: int) -> Proposal:
        proposal = await self.store.get_proposal(proposal_id)
        if proposal is None:
            raise LookupError(f"there is no proposal {proposal_id}")
        return proposal

    async def approve(self, proposal_id: int, *, user: str) -> Proposal:
        """Apply the stored fix now, then queue a read-only verification by the model.

        What runs is the action and arguments stored with the proposal: what
        the admin was shown. The model is not asked again what to do.
        """
        proposal = await self._proposal(proposal_id)
        if not await self.store.set_proposal_status(
            proposal_id, "approved", expect=("pending",), decided_by=user
        ):
            raise ProposalStateError(f"proposal {proposal_id} is {proposal.status}, not pending")

        try:
            run = await self.store.create_run(
                proposal.task_id, trigger="approval", triggered_by=user, proposal_id=proposal.id
            )
        except BaseException:
            await asyncio.shield(self._back_to_pending(proposal_id))
            raise
        entry = {
            "proposal_id": proposal.id,
            "action": proposal.action,
            "args": proposal.args,
            "approved_by": user,
        }
        try:
            result = await run_action(self.ctx, proposal.action, proposal.args, actor=user)
        except ActionUnavailable as e:
            # Nothing is known about the lab, so nothing is decided: the fix
            # goes back to waiting and can be approved again.
            await asyncio.shield(self._keep_waiting(run, proposal_id, entry, str(e)))
            raise ProposalUnavailable(f"not applied, still waiting: {e}") from e
        except (ActionRefused, ActionError) as e:
            await asyncio.shield(self._close_unapplied(run, proposal, "stale", str(e), entry))
        except asyncio.CancelledError:
            # The request or the API was stopped while labgrid was being asked.
            await asyncio.shield(self._close_unapplied(run, proposal, "failed", INTERRUPTED, entry))
            raise
        except Exception as e:
            logger.exception("approved agent action %s failed", proposal.action)
            await asyncio.shield(
                self._close_unapplied(run, proposal, "failed", f"{type(e).__name__}: {e}", entry)
            )
        else:
            # The lab is changed; a request that ends now must not lose the record of it.
            await asyncio.shield(self._record_applied(run, proposal_id, entry, result))
        return await self._proposal(proposal_id)

    async def _record_applied(self, run: AgentRun, proposal_id: int, entry: dict, result: str):
        await self.store.set_proposal_status(
            proposal_id, "applied", expect=("approved",), result=result
        )
        await self.store.append_log(run.id, "action", {**entry, "result": result})
        self._queue.put_nowait(run.id)

    async def _keep_waiting(self, run: AgentRun, proposal_id: int, entry: dict, why: str):
        await self._back_to_pending(proposal_id)
        await self.store.append_log(run.id, "action", {**entry, "not_applied": why})
        await self._finish(run, _RunState(), "failed", None, f"not applied: {why}")

    async def _back_to_pending(self, proposal_id: int) -> None:
        await self.store.set_proposal_status(
            proposal_id, "pending", expect=("approved",), clear_decision=True
        )

    async def _close_unapplied(
        self, run: AgentRun, proposal: Proposal, status: str, why: str, entry: dict
    ) -> None:
        await self.store.set_proposal_status(proposal.id, status, expect=("approved",), result=why)
        await self.store.append_log(run.id, "action", {**entry, "not_applied": why})
        await self._finish(run, _RunState(), "failed", None, f"not applied: {why}")

    async def ignore(self, proposal_id: int, *, user: str) -> Proposal:
        proposal = await self._proposal(proposal_id)
        if not await self.store.set_proposal_status(
            proposal_id, "ignored", expect=("pending",), decided_by=user
        ):
            raise ProposalStateError(f"proposal {proposal_id} is {proposal.status}, not pending")
        return await self._proposal(proposal_id)

    async def reset(self, proposal_id: int, *, user: str) -> Proposal:
        """Put an ignored fix back in front of the admins."""
        proposal = await self._proposal(proposal_id)
        if not await self.store.set_proposal_status(
            proposal_id, "pending", expect=("ignored",), decided_by=user
        ):
            raise ProposalStateError(f"proposal {proposal_id} is {proposal.status}, not ignored")
        return await self._proposal(proposal_id)

    async def _run_verification(self, run: AgentRun, state: _RunState) -> str:
        proposal = await self.store.get_proposal(run.proposal_id) if run.proposal_id else None
        if proposal is None:
            raise _RunFailed("the approved proposal of this run no longer exists")
        applied = f"Applied: {proposal.result}."
        state.applied = 1
        messages = [
            {"role": "system", "content": VERIFY_PROMPT},
            {
                "role": "user",
                "content": f"The fix: {proposal.title}\nAction: {proposal.action} "
                f"{json.dumps(proposal.args)}\nResult reported by the dashboard: "
                f"{proposal.result}\nThe current time is {time.time():.0f} (Unix seconds).",
            },
        ]
        tools = READ_TOOLS + ("report_finding",)
        try:
            verdict = await self._converse(run, state, messages, tools, None, self.verify_steps)
        except (LLMError, _RunFailed) as e:
            # The change is made either way; only the model's second look is missing.
            await self.store.append_log(run.id, "error", {"message": str(e)})
            return f"{applied} It could not be verified by the model: {e}"
        return f"{applied} {verdict}"
