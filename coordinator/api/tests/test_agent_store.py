"""Tests for AgentStore: task state, runs, the step log and proposals."""

from __future__ import annotations

import time

import pytest
import pytest_asyncio

from app.agent.store import AgentStore, fingerprint


@pytest_asyncio.fixture
async def store(tmp_path):
    s = AgentStore(str(tmp_path / "agent.db"))
    await s.initialize()
    await s.ensure_tasks({"cleanup": "20 6 * * *", "labgrid-config": "0 6 * * *"})
    return s


@pytest.mark.asyncio
async def test_tasks_start_disabled_with_their_default_cron(store):
    tasks = {t.task_id: t for t in await store.list_tasks()}
    assert set(tasks) == {"cleanup", "labgrid-config"}
    assert tasks["cleanup"].enabled is False
    assert tasks["cleanup"].cron_expression == "20 6 * * *"
    assert tasks["cleanup"].next_run_at is None


@pytest.mark.asyncio
async def test_ensure_tasks_keeps_what_an_admin_changed(store):
    await store.update_task("cleanup", enabled=True, cron_expression="0 3 * * *", updated_by="ann")
    await store.ensure_tasks({"cleanup": "20 6 * * *"})
    task = await store.get_task("cleanup")
    assert task.enabled is True
    assert task.cron_expression == "0 3 * * *"


@pytest.mark.asyncio
async def test_enabling_a_task_schedules_it_and_disabling_unschedules_it(store):
    now = time.time()
    task = await store.update_task("cleanup", enabled=True, updated_by="ann")
    assert task.next_run_at is not None and task.next_run_at > now
    assert task.updated_by == "ann"
    task = await store.update_task("cleanup", enabled=False, updated_by="ann")
    assert task.next_run_at is None


@pytest.mark.asyncio
async def test_invalid_cron_is_rejected_and_nothing_changes(store):
    with pytest.raises(ValueError):
        await store.update_task("cleanup", cron_expression="not a cron", updated_by="ann")
    assert (await store.get_task("cleanup")).cron_expression == "20 6 * * *"


@pytest.mark.asyncio
async def test_update_of_unknown_task_returns_none(store):
    assert await store.update_task("nope", enabled=True, updated_by="ann") is None


@pytest.mark.asyncio
async def test_due_tasks_are_enabled_ones_whose_time_has_come(store):
    await store.update_task("cleanup", enabled=True, updated_by="ann")
    task = await store.get_task("cleanup")
    assert await store.get_due_tasks(task.next_run_at - 1) == []
    due = await store.get_due_tasks(task.next_run_at + 1)
    assert [t.task_id for t in due] == ["cleanup"]

    await store.advance_task("cleanup", task.next_run_at + 1)
    after = await store.get_task("cleanup")
    assert after.last_run_at == task.next_run_at + 1
    assert after.next_run_at > task.next_run_at + 1
    assert await store.get_due_tasks(task.next_run_at + 1) == []


@pytest.mark.asyncio
async def test_run_lifecycle(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    assert run.status == "pending"
    assert run.started_at is None

    await store.start_run(run.id, model="qwen")
    assert (await store.get_run(run.id)).status == "running"

    await store.finish_run(
        run.id,
        status="succeeded",
        summary="all clean",
        steps=3,
        prompt_tokens=100,
        completion_tokens=20,
        findings=[{"severity": "info", "title": "ok", "detail": ""}],
    )
    done = await store.get_run(run.id)
    assert done.status == "succeeded"
    assert done.summary == "all clean"
    assert done.model == "qwen"
    assert done.steps == 3
    assert done.findings == [{"severity": "info", "title": "ok", "detail": ""}]
    assert done.finished_at >= done.started_at


@pytest.mark.asyncio
async def test_list_runs_is_newest_first_and_filters_by_task(store):
    a = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    b = await store.create_run("labgrid-config", trigger="scheduled", triggered_by="schedule")
    c = await store.create_run("cleanup", trigger="manual", triggered_by="ann")

    runs, total = await store.list_runs()
    assert [r.id for r in runs] == [c.id, b.id, a.id]
    assert total == 3

    runs, total = await store.list_runs(task_id="cleanup", limit=1)
    assert [r.id for r in runs] == [c.id]
    assert total == 2


@pytest.mark.asyncio
async def test_active_run_for_task(store):
    assert await store.has_active_run("cleanup") is False
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    assert await store.has_active_run("cleanup") is True
    await store.finish_run(run.id, status="failed", error_message="x")
    assert await store.has_active_run("cleanup") is False


@pytest.mark.asyncio
async def test_runs_interrupted_by_a_restart_are_marked_failed(store):
    pending = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    running = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    await store.start_run(running.id, model="qwen")
    done = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    await store.finish_run(done.id, status="succeeded")

    assert await store.fail_interrupted_runs() == 2
    assert (await store.get_run(pending.id)).status == "failed"
    assert "restart" in (await store.get_run(running.id)).error_message
    assert (await store.get_run(done.id)).status == "succeeded"


@pytest.mark.asyncio
async def test_finishing_a_run_twice_keeps_the_first_result(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    assert await store.finish_run(run.id, status="cancelled") is True
    assert await store.finish_run(run.id, status="succeeded", summary="late") is False
    assert (await store.get_run(run.id)).status == "cancelled"


@pytest.mark.asyncio
async def test_log_entries_come_back_in_order_and_after_a_cursor(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    first = await store.append_log(run.id, "tool_call", {"name": "list_places"})
    await store.append_log(run.id, "tool_result", {"name": "list_places", "output": "[]"})

    entries = await store.get_log(run.id)
    assert [e.kind for e in entries] == ["tool_call", "tool_result"]
    assert entries[0].content == {"name": "list_places"}

    later = await store.get_log(run.id, after=first)
    assert [e.kind for e in later] == ["tool_result"]


@pytest.mark.asyncio
async def test_fingerprint_ignores_argument_order():
    assert fingerprint("a", {"x": 1, "y": 2}) == fingerprint("a", {"y": 2, "x": 1})
    assert fingerprint("a", {"x": 1}) != fingerprint("b", {"x": 1})
    assert fingerprint("a", {"x": 1}) != fingerprint("a", {"x": 2})


async def _propose(store, run, **kw):
    fields = {
        "run_id": run.id,
        "task_id": "cleanup",
        "action": "delete_place",
        "args": {"place": "old"},
        "title": "Delete place old",
        "reason": "no resources",
        "risk": "approval",
    }
    fields.update(kw)
    return await store.create_proposal(**fields)


@pytest.mark.asyncio
async def test_same_fix_is_not_proposed_twice_while_pending(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    first, created = await _propose(store, run)
    assert created is True and first.status == "pending"
    again, created = await _propose(store, run)
    assert created is False and again.id == first.id
    assert len(await store.list_proposals()) == 1


@pytest.mark.asyncio
async def test_an_ignored_fix_stays_ignored_until_reset(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    first, _ = await _propose(store, run)
    assert await store.set_proposal_status(
        first.id, "ignored", expect=("pending",), decided_by="ann"
    )
    again, created = await _propose(store, run)
    assert created is False and again.status == "ignored"

    assert await store.set_proposal_status(first.id, "pending", expect=("ignored",))
    assert (await store.get_proposal(first.id)).status == "pending"


@pytest.mark.asyncio
async def test_a_fix_that_was_applied_can_be_proposed_again_later(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    first, _ = await _propose(store, run)
    await store.set_proposal_status(first.id, "applied", expect=("pending",), result="done")
    again, created = await _propose(store, run)
    assert created is True and again.id != first.id


@pytest.mark.asyncio
async def test_status_change_needs_the_expected_current_status(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    p, _ = await _propose(store, run)
    assert await store.set_proposal_status(p.id, "approved", expect=("pending",), decided_by="a")
    # A second approve of the same proposal must not go through.
    assert not await store.set_proposal_status(
        p.id, "approved", expect=("pending",), decided_by="b"
    )
    got = await store.get_proposal(p.id)
    assert got.decided_by == "a"
    assert got.decided_at is not None


@pytest.mark.asyncio
async def test_list_proposals_filters_by_status(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    a, _ = await _propose(store, run)
    b, _ = await _propose(store, run, args={"place": "other"})
    await store.set_proposal_status(b.id, "ignored", expect=("pending",))
    assert [p.id for p in await store.list_proposals(status="pending")] == [a.id]
    assert {p.id for p in await store.list_proposals()} == {a.id, b.id}


@pytest.mark.asyncio
async def test_prune_removes_old_finished_runs_and_their_log_but_keeps_proposals(store):
    old = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    await store.append_log(old.id, "model", {"text": "hi"})
    prop, _ = await _propose(store, old)
    await store.finish_run(old.id, status="succeeded")
    active = await store.create_run("cleanup", trigger="manual", triggered_by="ann")

    assert await store.prune_runs(before=time.time() + 10) == 1
    assert await store.get_run(old.id) is None
    assert await store.get_log(old.id) == []
    assert await store.get_run(active.id) is not None
    kept = await store.get_proposal(prop.id)
    assert kept is not None and kept.run_id is None


@pytest.mark.asyncio
async def test_approvals_cut_off_by_a_restart_are_closed(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    stuck, _ = await store.create_proposal(
        run_id=run.id,
        task_id="cleanup",
        action="delete_place",
        args={"place": "a"},
        title="Delete a",
        reason=None,
        risk="approval",
    )
    waiting, _ = await store.create_proposal(
        run_id=run.id,
        task_id="cleanup",
        action="delete_place",
        args={"place": "b"},
        title="Delete b",
        reason=None,
        risk="approval",
    )
    await store.set_proposal_status(stuck.id, "approved", expect=("pending",), decided_by="ann")

    assert await store.fail_interrupted_proposals() == 1
    after = await store.get_proposal(stuck.id)
    assert after.status == "failed" and "interrupted" in after.result
    assert (await store.get_proposal(waiting.id)).status == "pending"
    # The fix can be proposed again: nobody knows whether it was applied.
    assert await store.find_open_proposal(stuck.fingerprint) is None


@pytest.mark.asyncio
async def test_proposals_are_counted_without_a_list_limit(store):
    run = await store.create_run("cleanup", trigger="manual", triggered_by="ann")
    for i in range(7):
        await store.create_proposal(
            run_id=run.id,
            task_id="cleanup",
            action="delete_place",
            args={"place": f"p{i}"},
            title=f"Delete p{i}",
            reason=None,
            risk="approval",
        )
    assert await store.count_proposals("pending") == 7
    assert len(await store.list_proposals(status="pending", limit=3)) == 3
    assert await store.count_proposals("ignored") == 0
