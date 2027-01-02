"""REST surface of the lab agent: admin-only, off without a model, approve applies the fix."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from app.agent.context import AgentContext
from app.agent.llm import LLMReply
from app.agent.runner import AgentRunner
from app.agent.scheduler import AgentScheduler
from app.agent.store import AgentStore
from app.agent.tasks import TASKS, default_crons
from app.auth.store import AuthStore
from app.board_health.store import BoardHealthStore
from app.models import PlaceModel
from app.places.hold_limits import PlaceHoldLimitStore
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder

from .conftest import MockCoordinatorClient


class FakeLLM:
    model = "fake-model"
    is_configured = True

    def __init__(self):
        self.script: list[LLMReply] = []

    async def chat(self, messages, tools=None):
        return self.script.pop(0)


def say(text):
    return LLMReply(content=text, tool_calls=[], message={"role": "assistant", "content": text})


@pytest.fixture
def agent_client(tmp_path):
    """TestClient with the agent wired up (scripted model, worker not started)."""
    from app.main import app

    db = str(tmp_path / "h.db")
    loop = asyncio.new_event_loop()
    recorder = Recorder(db)
    loop.run_until_complete(recorder.start())
    auth = AuthStore(db)
    health = BoardHealthStore(db)
    loop.run_until_complete(health.initialize())
    store = AgentStore(db)
    loop.run_until_complete(store.initialize())
    loop.run_until_complete(store.ensure_tasks(default_crons()))
    coordinator = MockCoordinatorClient()
    ctx = AgentContext(
        client=coordinator,
        recorder=recorder,
        place_store=PlaceAcquisitionStore(db),
        hold_limits=PlaceHoldLimitStore(db, fallback_default_seconds=28800),
        health_store=health,
        agent_store=store,
    )
    llm = FakeLLM()
    runner = AgentRunner(store, llm, ctx)
    enabled = {"on": True}

    @asynccontextmanager
    async def _lifespan(_app):
        _app.state.coordinator = coordinator
        _app.state.recorder = recorder
        _app.state.auth_store = auth
        _app.state.bootstrap_token = None
        _app.state.place_acq_store = ctx.place_store
        _app.state.place_hold_limits = ctx.hold_limits
        _app.state.agent_store = store if enabled["on"] else None
        _app.state.agent_runner = runner if enabled["on"] else None
        _app.state.agent_scheduler = AgentScheduler(store, runner) if enabled["on"] else None
        yield

    original = app.router.lifespan_context
    app.router.lifespan_context = _lifespan

    def open_client(*, agent_enabled=True):
        enabled["on"] = agent_enabled
        return TestClient(app)

    class Env:
        pass

    env = Env()
    env.open, env.loop, env.store, env.runner, env.llm = open_client, loop, store, runner, llm
    env.coordinator, env.ctx, env.auth = coordinator, ctx, auth

    def login(client, username, role="user"):
        loop.run_until_complete(auth.create_user(username=username, password="pw", role=role))
        assert (
            client.post(
                "/api/auth/login", json={"username": username, "password": "pw"}
            ).status_code
            == 200
        )

    env.login = login
    yield env
    app.router.lifespan_context = original
    app.state.agent_store = app.state.agent_runner = app.state.agent_scheduler = None
    loop.run_until_complete(recorder.stop())
    loop.close()


def _propose(env, place="old"):
    """Put one pending delete_place proposal in the store, as a run would."""
    env.coordinator._places[place] = PlaceModel(name=place)

    async def make():
        run = await env.store.create_run("cleanup", trigger="manual", triggered_by="ann")
        await env.store.finish_run(run.id, status="succeeded")
        proposal, _ = await env.store.create_proposal(
            run_id=run.id,
            task_id="cleanup",
            action="delete_place",
            args={"place": place},
            title=f"Delete place '{place}'",
            reason="unused",
            risk="approval",
        )
        return proposal

    return env.loop.run_until_complete(make())


# --- Access ---


def test_everything_needs_an_admin(agent_client):
    from app.routers.agent import router

    routes = sorted(
        (method.lower(), "/api" + route.path.replace("{task_id}", "cleanup"))
        for route in router.routes
        for method in route.methods
    )
    routes = [(m, p.replace("{run_id}", "1").replace("{proposal_id}", "1")) for m, p in routes]
    assert len(routes) == 11
    with agent_client.open() as c:
        for method, path in routes:
            assert getattr(c, method)(path).status_code == 401, path
        agent_client.login(c, "alice")
        for method, path in routes:
            assert getattr(c, method)(path).status_code == 403, path
    assert agent_client.loop.run_until_complete(agent_client.store.list_runs())[1] == 0


def test_without_a_model_the_agent_reports_disabled_and_the_rest_is_404(agent_client):
    with agent_client.open(agent_enabled=False) as c:
        agent_client.login(c, "root", role="admin")
        assert c.get("/api/agent/status").json() == {"enabled": False}
        assert c.get("/api/agent/tasks").status_code == 404
        assert c.post("/api/agent/tasks/cleanup/run").status_code == 404
        assert c.get("/api/agent/proposals").status_code == 404


def test_status_when_enabled(agent_client):
    proposal = _propose(agent_client)
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        status = c.get("/api/agent/status").json()
    assert status == {
        "enabled": True,
        "model": "fake-model",
        "running_run_id": None,
        "queued": 0,
        "pending_proposals": 1,
    }
    assert proposal.status == "pending"


# --- Tasks ---


def test_tasks_are_listed_with_their_definition_and_switch(agent_client):
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        tasks = {t["id"]: t for t in c.get("/api/agent/tasks").json()}
    assert set(tasks) == set(TASKS)
    cleanup = tasks["cleanup"]
    assert cleanup["title"] == "Cleanup"
    assert cleanup["enabled"] is False
    assert cleanup["cron_expression"] == cleanup["default_cron"] == "20 6 * * *"
    assert cleanup["next_run_at"] is None
    assert cleanup["last_run"] is None
    by_name = {a["name"]: a for a in cleanup["actions"]}
    assert by_name["clear_hold_limit_override"]["applies"] == "automatically"
    assert by_name["delete_place"]["applies"] == "after approval"
    # Outside the cleanup task even a safe action waits for an admin.
    other = {a["name"]: a for a in tasks["dashboard-settings"]["actions"]}
    assert other["clear_hold_limit_override"]["applies"] == "after approval"


def test_a_task_shows_its_own_last_run_not_a_verification_run(agent_client):
    async def seed():
        own = await agent_client.store.create_run("cleanup", trigger="manual", triggered_by="a")
        await agent_client.store.finish_run(own.id, status="succeeded", summary="mine")
        check = await agent_client.store.create_run(
            "cleanup", trigger="approval", triggered_by="a", proposal_id=None
        )
        return own, check

    own, _check = agent_client.loop.run_until_complete(seed())
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        task = next(t for t in c.get("/api/agent/tasks").json() if t["id"] == "cleanup")
        assert task["last_run"]["id"] == own.id
        # A verification run in the queue does not count as the task running.
        assert task["active"] is False
        run = c.post("/api/agent/tasks/cleanup/run").json()
        task = next(t for t in c.get("/api/agent/tasks").json() if t["id"] == "cleanup")
        assert task["active"] is True and task["last_run"]["id"] == run["id"]


def test_a_task_can_be_switched_on_and_rescheduled(agent_client):
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        r = c.put(
            "/api/agent/tasks/cleanup", json={"enabled": True, "cron_expression": "0 3 * * *"}
        )
        assert r.status_code == 200
        body = r.json()
        assert body["enabled"] is True
        assert body["cron_expression"] == "0 3 * * *"
        assert body["next_run_at"] is not None
        assert body["updated_by"] == "root"

        assert (
            c.put("/api/agent/tasks/cleanup", json={"enabled": False}).json()["next_run_at"] is None
        )
        assert (
            c.put("/api/agent/tasks/cleanup", json={"cron_expression": "nope"}).status_code == 422
        )
        assert c.put("/api/agent/tasks/missing", json={"enabled": True}).status_code == 404


def test_run_now_queues_a_manual_run_once(agent_client):
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        r = c.post("/api/agent/tasks/cleanup/run")
        assert r.status_code == 202
        run = r.json()
        assert (run["task_id"], run["status"], run["trigger"]) == ("cleanup", "pending", "manual")
        assert run["triggered_by"] == "root"
        # A second click while it is queued does not stack another run.
        assert c.post("/api/agent/tasks/cleanup/run").status_code == 409
        assert c.post("/api/agent/tasks/missing/run").status_code == 404

        task = next(t for t in c.get("/api/agent/tasks").json() if t["id"] == "cleanup")
        assert task["last_run"]["id"] == run["id"]


# --- Runs ---


def test_run_list_and_detail_with_an_incremental_log(agent_client):
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        run_id = c.post("/api/agent/tasks/labgrid-config/run").json()["id"]
        agent_client.llm.script = [say("All clean.")]
        agent_client.loop.run_until_complete(agent_client.runner.execute(run_id))

        listing = c.get("/api/agent/runs", params={"task_id": "labgrid-config"}).json()
        assert listing["total"] == 1
        assert listing["runs"][0]["status"] == "succeeded"
        assert "log" not in listing["runs"][0]

        detail = c.get(f"/api/agent/runs/{run_id}").json()
        assert detail["summary"] == "All clean."
        assert [e["kind"] for e in detail["log"]] == ["model"]
        last = detail["log"][-1]["id"]
        assert c.get(f"/api/agent/runs/{run_id}", params={"after": last}).json()["log"] == []
        assert c.get("/api/agent/runs/9999").status_code == 404


def test_cancel_a_queued_run(agent_client):
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        run_id = c.post("/api/agent/tasks/cleanup/run").json()["id"]
        r = c.post(f"/api/agent/runs/{run_id}/cancel")
        assert r.status_code == 200
        assert r.json()["status"] == "cancelled"
        assert c.post(f"/api/agent/runs/{run_id}/cancel").status_code == 409
        assert c.post("/api/agent/runs/9999/cancel").status_code == 404


# --- Proposals ---


def test_approve_applies_the_fix_and_reports_the_result(agent_client):
    proposal = _propose(agent_client)
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        listed = c.get("/api/agent/proposals", params={"status": "pending"}).json()
        assert [p["id"] for p in listed] == [proposal.id]
        assert listed[0]["title"] == "Delete place 'old'"
        assert listed[0]["args"] == {"place": "old"}

        r = c.post(f"/api/agent/proposals/{proposal.id}/approve")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "applied"
        assert body["decided_by"] == "root"
        assert "deleted place 'old'" in body["result"]
        assert "old" not in agent_client.coordinator._places

        assert c.post(f"/api/agent/proposals/{proposal.id}/approve").status_code == 409
        assert c.post("/api/agent/proposals/9999/approve").status_code == 404
        assert c.get("/api/agent/proposals", params={"status": "pending"}).json() == []


def test_approving_a_stale_fix_changes_nothing_and_says_why(agent_client):
    proposal = _propose(agent_client)
    agent_client.coordinator._places["old"].acquired = "ci/runner"
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        body = c.post(f"/api/agent/proposals/{proposal.id}/approve").json()
    assert body["status"] == "stale"
    assert "acquired" in body["result"]
    assert "old" in agent_client.coordinator._places


def test_approving_while_the_lab_cannot_be_checked_leaves_the_fix_waiting(agent_client):
    proposal = _propose(agent_client)
    agent_client.coordinator._connected = False
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        r = c.post(f"/api/agent/proposals/{proposal.id}/approve")
        assert r.status_code == 503
        assert "still waiting" in r.json()["detail"]
        [listed] = c.get("/api/agent/proposals", params={"status": "pending"}).json()
        assert listed["id"] == proposal.id and listed["decided_by"] is None
    assert "old" in agent_client.coordinator._places


def test_ignore_then_reset(agent_client):
    proposal = _propose(agent_client)
    with agent_client.open() as c:
        agent_client.login(c, "root", role="admin")
        assert c.post(f"/api/agent/proposals/{proposal.id}/ignore").json()["status"] == "ignored"
        assert c.post(f"/api/agent/proposals/{proposal.id}/approve").status_code == 409
        assert "old" in agent_client.coordinator._places
        assert c.post(f"/api/agent/proposals/{proposal.id}/reset").json()["status"] == "pending"
        assert c.post(f"/api/agent/proposals/{proposal.id}/reset").status_code == 409
