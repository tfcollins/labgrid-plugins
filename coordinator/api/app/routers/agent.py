"""REST API of the lab agent: tasks, runs, and the fixes it proposes. Admin only."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..agent.actions import ACTIONS
from ..agent.runner import AgentRunner, ProposalStateError, ProposalUnavailable
from ..agent.store import AgentRun, AgentStore, AgentTaskState
from ..agent.tasks import TASKS, TaskDef
from ..auth.dependencies import require_admin
from ..auth.store import User

router = APIRouter(tags=["agent"], prefix="/agent")

PROPOSAL_STATUSES = (
    "pending",
    "approved",
    "applied",
    "failed",
    "stale",
    "ignored",
    "auto_applied",
)


class UpdateTaskRequest(BaseModel):
    enabled: bool | None = None
    cron_expression: str | None = Field(default=None, min_length=1, max_length=64)


def _runner(request: Request) -> AgentRunner:
    runner = getattr(request.app.state, "agent_runner", None)
    if runner is None:
        raise HTTPException(
            status_code=404,
            detail="the agent is not enabled (LG_AGENT_LLM_URL and LG_AGENT_LLM_MODEL are not set)",
        )
    return runner


def _store(request: Request) -> AgentStore:
    _runner(request)
    return request.app.state.agent_store


def _run_dict(run: AgentRun) -> dict:
    return asdict(run)


def _task_dict(
    task: TaskDef, state: AgentTaskState | None, last_run: AgentRun | None, active: bool
) -> dict:
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "default_cron": task.default_cron,
        "enabled": bool(state and state.enabled),
        "cron_expression": state.cron_expression if state else task.default_cron,
        "last_run_at": state.last_run_at if state else None,
        "next_run_at": state.next_run_at if state else None,
        "updated_by": state.updated_by if state else None,
        "updated_at": state.updated_at if state else None,
        "actions": [
            {
                "name": name,
                "summary": ACTIONS[name].summary,
                "applies": "automatically"
                if ACTIONS[name].risk == "safe" and task.auto_apply_safe
                else "after approval",
            }
            for name in task.actions
        ],
        "housekeeping": list(task.housekeeping),
        "last_run": _run_dict(last_run) if last_run else None,
        # Waiting or running; while true, "run" answers 409.
        "active": active,
    }


async def _describe_task(store: AgentStore, task: TaskDef) -> dict:
    state = await store.get_task(task.id)
    return _task_dict(
        task,
        state,
        await store.last_task_run(task.id),
        await store.has_active_run(task.id),
    )


@router.get("/status")
async def get_status(request: Request, _user: User = Depends(require_admin)):
    runner = getattr(request.app.state, "agent_runner", None)
    if runner is None:
        return {"enabled": False}
    store: AgentStore = request.app.state.agent_store
    pending = await store.count_proposals("pending")
    return {
        "enabled": True,
        "model": runner.llm.model,
        **runner.status(),
        "pending_proposals": pending,
    }


# --- Tasks ---


@router.get("/tasks")
async def list_tasks(request: Request, _user: User = Depends(require_admin)):
    store = _store(request)
    return [await _describe_task(store, task) for task in TASKS.values()]


@router.put("/tasks/{task_id}")
async def update_task(
    task_id: str,
    body: UpdateTaskRequest,
    request: Request,
    user: User = Depends(require_admin),
):
    store = _store(request)
    task = TASKS.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"unknown task '{task_id}'")
    try:
        state = await store.update_task(
            task_id,
            enabled=body.enabled,
            cron_expression=body.cron_expression,
            updated_by=user.username,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if state is None:
        raise HTTPException(status_code=404, detail=f"unknown task '{task_id}'")
    return await _describe_task(store, task)


@router.post("/tasks/{task_id}/run", status_code=202)
async def run_task_now(task_id: str, request: Request, user: User = Depends(require_admin)):
    runner = _runner(request)
    if task_id not in TASKS:
        raise HTTPException(status_code=404, detail=f"unknown task '{task_id}'")
    if await runner.store.has_active_run(task_id):
        raise HTTPException(
            status_code=409, detail=f"task '{task_id}' is already queued or running"
        )
    run = await runner.enqueue(task_id, trigger="manual", triggered_by=user.username)
    return _run_dict(run)


# --- Runs ---


@router.get("/runs")
async def list_runs(
    request: Request,
    task_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _user: User = Depends(require_admin),
):
    runs, total = await _store(request).list_runs(task_id=task_id, limit=limit, offset=offset)
    return {"runs": [_run_dict(r) for r in runs], "total": total}


@router.get("/runs/{run_id}")
async def get_run(
    run_id: int,
    request: Request,
    after: int = Query(default=0, ge=0, description="Only log entries with a larger id"),
    _user: User = Depends(require_admin),
):
    store = _store(request)
    run = await store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"there is no run {run_id}")
    log = await store.get_log(run_id, after=after)
    return {**_run_dict(run), "log": [asdict(entry) for entry in log]}


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: int, request: Request, _user: User = Depends(require_admin)):
    runner = _runner(request)
    if await runner.store.get_run(run_id) is None:
        raise HTTPException(status_code=404, detail=f"there is no run {run_id}")
    if not await runner.cancel(run_id):
        raise HTTPException(status_code=409, detail=f"run {run_id} has already finished")
    run = await runner.store.get_run(run_id)
    return _run_dict(run)


# --- Proposals ---


@router.get("/proposals")
async def list_proposals(
    request: Request,
    status: str | None = None,
    limit: int = Query(default=200, ge=1, le=500),
    _user: User = Depends(require_admin),
):
    if status is not None and status not in PROPOSAL_STATUSES:
        raise HTTPException(status_code=422, detail=f"unknown proposal status '{status}'")
    proposals = await _store(request).list_proposals(status=status, limit=limit)
    return [asdict(p) for p in proposals]


async def _decide(request: Request, proposal_id: int, verb: str, user: User) -> dict:
    runner = _runner(request)
    try:
        proposal = await getattr(runner, verb)(proposal_id, user=user.username)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ProposalStateError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ProposalUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return asdict(proposal)


@router.post("/proposals/{proposal_id}/approve")
async def approve_proposal(proposal_id: int, request: Request, user: User = Depends(require_admin)):
    """Apply the stored fix now. The answer's status says whether it was applied
    (``applied``), no longer applicable (``stale``) or failed (``failed``)."""
    return await _decide(request, proposal_id, "approve", user)


@router.post("/proposals/{proposal_id}/ignore")
async def ignore_proposal(proposal_id: int, request: Request, user: User = Depends(require_admin)):
    return await _decide(request, proposal_id, "ignore", user)


@router.post("/proposals/{proposal_id}/reset")
async def reset_proposal(proposal_id: int, request: Request, user: User = Depends(require_admin)):
    """Put an ignored fix back among the pending ones."""
    return await _decide(request, proposal_id, "reset", user)
