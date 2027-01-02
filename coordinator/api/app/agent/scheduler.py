"""Background loop that queues the agent's enabled tasks on their cron schedule."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .store import AgentStore

logger = logging.getLogger(__name__)


class AgentScheduler:
    def __init__(self, store: AgentStore, runner: Any, *, check_interval: float = 30.0):
        self.store = store
        self.runner = runner
        self.check_interval = check_interval
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run_loop())
            logger.info("Agent scheduler started (every %.0fs).", self.check_interval)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Agent scheduler check failed: %s", e, exc_info=True)
            await asyncio.sleep(self.check_interval)

    async def check_once(self, now: float | None = None) -> list[str]:
        """Queue every enabled task whose time has come; return the ids queued."""
        now = time.time() if now is None else now
        queued: list[str] = []
        for task in await self.store.get_due_tasks(now):
            # Advance first, so a task that cannot be queued is not retried every
            # 30 seconds, and a slot missed while a run was busy is not replayed.
            await self.store.advance_task(task.task_id, now)
            if await self.store.has_active_run(task.task_id):
                logger.info("Agent task %s is still running; skipping this slot", task.task_id)
                continue
            try:
                await self.runner.enqueue(
                    task.task_id, trigger="scheduled", triggered_by="schedule"
                )
            except Exception as e:
                logger.error("Could not queue agent task %s: %s", task.task_id, e)
                continue
            logger.info("Queued scheduled agent task %s", task.task_id)
            queued.append(task.task_id)
        return queued
