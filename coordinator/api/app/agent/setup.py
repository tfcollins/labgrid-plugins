"""Builds and starts the lab agent at API startup, when a model is configured."""

from __future__ import annotations

import logging
from typing import Any

from .context import AgentContext
from .llm import LLMClient
from .runner import AgentRunner
from .scheduler import AgentScheduler
from .store import AgentStore
from .tasks import default_crons

logger = logging.getLogger(__name__)


async def start_agent(state: Any, settings: Any) -> None:
    """Set ``state.agent_store``, ``agent_runner`` and ``agent_scheduler``.

    All three stay None when no model is configured; the routes then answer
    that the agent is not enabled. *state* is the app state, which already
    carries the coordinator client and the stores.
    """
    state.agent_store = state.agent_runner = state.agent_scheduler = state.agent_llm = None
    if not (settings.agent_llm_url and settings.agent_llm_model):
        logger.info("Lab agent is off (LG_AGENT_LLM_URL / LG_AGENT_LLM_MODEL not set).")
        return

    store = AgentStore(settings.database_path)
    await store.initialize()
    await store.ensure_tasks(default_crons())
    stranded = await store.fail_interrupted_runs()
    if stranded:
        logger.warning(
            "Marked %d agent run(s) interrupted by the last restart as failed.", stranded
        )
    cut_off = await store.fail_interrupted_proposals()
    if cut_off:
        logger.warning(
            "%d approved fix(es) were being applied when the API stopped; marked failed. "
            "Check the lab: they may or may not have been applied.",
            cut_off,
        )

    key = settings.agent_llm_api_key
    llm = LLMClient(
        settings.agent_llm_url,
        settings.agent_llm_model,
        api_key=key.get_secret_value() if key else None,
        timeout=settings.agent_llm_timeout_seconds,
    )
    ctx = AgentContext(
        client=state.coordinator,
        recorder=state.recorder,
        place_store=state.place_acq_store,
        hold_limits=state.place_hold_limits,
        health_store=state.board_health_store,
        agent_store=store,
        netbox=getattr(state, "netbox", None),
        catalog=getattr(state, "catalog", None),
        api_name=settings.api_name,
        event_retention_days=settings.event_retention_days,
        health_run_retention_days=settings.health_run_retention_days,
        agent_run_retention_days=settings.agent_run_retention_days,
        recovery_upload_dir=settings.recovery_upload_dir,
    )
    runner = AgentRunner(
        store,
        llm,
        ctx,
        max_steps=settings.agent_max_steps,
        run_timeout=settings.agent_run_timeout_seconds,
    )
    runner.start()
    scheduler = AgentScheduler(store, runner)
    scheduler.start()
    state.agent_store, state.agent_runner = store, runner
    state.agent_scheduler, state.agent_llm = scheduler, llm
    logger.info(
        "Lab agent is on: model %s at %s; tasks run only once an admin enables them.",
        settings.agent_llm_model,
        settings.agent_llm_url,
    )


async def stop_agent(state: Any) -> None:
    scheduler = getattr(state, "agent_scheduler", None)
    runner = getattr(state, "agent_runner", None)
    llm = getattr(state, "agent_llm", None)
    if scheduler is not None:
        await scheduler.stop()
    if runner is not None:
        await runner.stop()
    if llm is not None:
        await llm.close()
