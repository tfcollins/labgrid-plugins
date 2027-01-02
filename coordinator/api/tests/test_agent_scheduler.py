"""The agent scheduler queues enabled tasks when their cron time comes."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.agent.scheduler import AgentScheduler
from app.agent.store import AgentStore
from app.agent.tasks import default_crons


class FakeRunner:
    def __init__(self, store):
        self.store = store
        self.queued: list[tuple[str, str, str | None]] = []
        self.fail = False

    async def enqueue(self, task_id, *, trigger, triggered_by):
        if self.fail:
            raise RuntimeError("queue is broken")
        self.queued.append((task_id, trigger, triggered_by))
        return await self.store.create_run(task_id, trigger=trigger, triggered_by=triggered_by)


@pytest_asyncio.fixture
async def env(tmp_path):
    store = AgentStore(str(tmp_path / "a.db"))
    await store.initialize()
    await store.ensure_tasks(default_crons())
    runner = FakeRunner(store)
    scheduler = AgentScheduler(store, runner, check_interval=0.01)
    yield store, runner, scheduler
    await scheduler.stop()


@pytest.mark.asyncio
async def test_a_due_task_is_queued_once_and_rescheduled(env):
    store, runner, scheduler = env
    task = await store.update_task("cleanup", enabled=True, updated_by="ann")
    due = task.next_run_at + 1

    assert await scheduler.check_once(now=task.next_run_at - 1) == []
    assert await scheduler.check_once(now=due) == ["cleanup"]
    assert runner.queued == [("cleanup", "scheduled", "schedule")]
    after = await store.get_task("cleanup")
    assert after.last_run_at == due and after.next_run_at > due
    assert await scheduler.check_once(now=due) == []


@pytest.mark.asyncio
async def test_disabled_tasks_never_run(env):
    store, runner, scheduler = env
    assert await scheduler.check_once(now=10**12) == []
    assert runner.queued == []


@pytest.mark.asyncio
async def test_a_task_that_is_still_running_is_not_queued_again(env):
    store, runner, scheduler = env
    task = await store.update_task("cleanup", enabled=True, updated_by="ann")
    await store.create_run("cleanup", trigger="manual", triggered_by="ann")

    assert await scheduler.check_once(now=task.next_run_at + 1) == []
    assert runner.queued == []
    # The missed slot is not replayed later: the task waits for its next time.
    assert (await store.get_task("cleanup")).next_run_at > task.next_run_at + 1


@pytest.mark.asyncio
async def test_one_failing_task_does_not_stop_the_others(env):
    store, runner, scheduler = env
    a = await store.update_task("cleanup", enabled=True, updated_by="ann")
    b = await store.update_task("labgrid-config", enabled=True, updated_by="ann")
    now = max(a.next_run_at, b.next_run_at) + 1

    calls = []
    original = runner.enqueue

    async def flaky(task_id, **kw):
        calls.append(task_id)
        if len(calls) == 1:
            raise RuntimeError("queue is broken")
        return await original(task_id, **kw)

    runner.enqueue = flaky
    queued = await scheduler.check_once(now=now)
    assert len(calls) == 2
    assert len(queued) == 1


@pytest.mark.asyncio
async def test_the_background_loop_picks_up_due_tasks(env):
    import asyncio
    import time

    import aiosqlite

    store, runner, scheduler = env
    await store.update_task("cleanup", enabled=True, updated_by="ann")
    async with aiosqlite.connect(store.db_path) as conn:
        await conn.execute(
            "UPDATE agent_tasks SET next_run_at = ? WHERE task_id = 'cleanup'", (time.time() - 5,)
        )
        await conn.commit()
    scheduler.start()
    for _ in range(100):
        if runner.queued:
            break
        await asyncio.sleep(0.01)
    assert runner.queued == [("cleanup", "scheduled", "schedule")]
