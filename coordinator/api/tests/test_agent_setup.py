"""Startup wiring of the lab agent: off without a model, clean state with one."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agent.setup import start_agent, stop_agent
from app.agent.store import AgentStore
from app.agent.tasks import TASKS
from app.board_health.store import BoardHealthStore
from app.config import Settings
from app.places.hold_limits import PlaceHoldLimitStore
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder


async def _state(tmp_path):
    db = str(tmp_path / "h.db")
    recorder = Recorder(db)
    await recorder.start()
    health = BoardHealthStore(db)
    await health.initialize()
    return SimpleNamespace(
        coordinator=SimpleNamespace(connected=True),
        recorder=recorder,
        place_acq_store=PlaceAcquisitionStore(db),
        place_hold_limits=PlaceHoldLimitStore(db, fallback_default_seconds=28800),
        board_health_store=health,
        netbox=None,
        catalog=None,
    ), db


@pytest.mark.asyncio
async def test_without_a_model_url_nothing_is_started(tmp_path):
    state, db = await _state(tmp_path)
    await start_agent(state, Settings(database_path=db))
    assert state.agent_runner is None
    assert state.agent_scheduler is None
    await stop_agent(state)
    await state.recorder.stop()


@pytest.mark.asyncio
async def test_a_url_without_a_model_name_is_not_enough(tmp_path):
    state, db = await _state(tmp_path)
    await start_agent(state, Settings(database_path=db, agent_llm_url="http://model.mock/v1"))
    assert state.agent_runner is None
    await state.recorder.stop()


@pytest.mark.asyncio
async def test_with_a_model_the_agent_starts_with_every_task_disabled(tmp_path):
    state, db = await _state(tmp_path)
    settings = Settings(
        database_path=db,
        agent_llm_url="http://model.mock/v1",
        agent_llm_model="qwen",
        agent_llm_api_key="s3cret",
        agent_max_steps=7,
        agent_run_timeout_seconds=33,
        event_retention_days=90,
        api_name="dash",
        recovery_upload_dir=str(tmp_path / "up"),
    )
    # A run left open by the previous API process.
    old = AgentStore(db)
    await old.initialize()
    stranded = await old.create_run("cleanup", trigger="manual", triggered_by="ann")
    cut_off, _ = await old.create_proposal(
        run_id=stranded.id,
        task_id="cleanup",
        action="delete_place",
        args={"place": "p"},
        title="Delete p",
        reason=None,
        risk="approval",
    )
    await old.set_proposal_status(cut_off.id, "approved", expect=("pending",), decided_by="ann")

    await start_agent(state, settings)
    try:
        runner = state.agent_runner
        assert runner.llm.model == "qwen" and runner.llm.api_key == "s3cret"
        assert (runner.max_steps, runner.run_timeout) == (7, 33)
        assert runner.ctx.event_retention_days == 90
        assert runner.ctx.api_name == "dash"
        assert runner.ctx.recovery_upload_dir == str(tmp_path / "up")
        assert runner.ctx.client is state.coordinator

        tasks = await state.agent_store.list_tasks()
        assert {t.task_id for t in tasks} == set(TASKS)
        assert not any(t.enabled for t in tasks)
        assert (await state.agent_store.get_run(stranded.id)).status == "failed"
        # An approval cut off by the restart is not left "being applied" for ever.
        assert (await state.agent_store.get_proposal(cut_off.id)).status == "failed"
        assert state.agent_scheduler is not None
    finally:
        await stop_agent(state)
        await state.recorder.stop()
