"""Tests for board health REST API router."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.auth.store import AuthStore
from app.board_health.runner import HealthCheckRunner
from app.board_health.scheduler import HealthCheckScheduler
from app.board_health.store import BoardHealthStore
from app.catalog import BoardCatalog, BoardEntry
from app.main import app
from app.models import PlaceModel
from app.recorder import Recorder


@pytest.fixture
def health_client(tmp_path, mock_client):
    db_path = str(tmp_path / "test_health.db")
    loop = asyncio.new_event_loop()
    rec = Recorder(db_path)
    loop.run_until_complete(rec.start())
    auth_store = AuthStore(db_path)
    health_store = BoardHealthStore(db_path)
    loop.run_until_complete(health_store.initialize())

    mock_client._places["mini2"] = PlaceModel(
        name="mini2",
        tags={"daughter-board": "adrv9002", "carrier": "zcu102", "boot-strategy": "BootFPGASoC"},
    )
    mock_client._places["tron"] = PlaceModel(
        name="tron",
        tags={
            "daughter-board": "adrv9009zu11eg",
            "carrier": "adrv2crr-fmc",
            "boot-strategy": "BootZynqMPJTAG",
        },
    )

    catalog = BoardCatalog(
        boards={
            "adrv9002": BoardEntry(image="2023_R2_P1"),
            "adrv9009zu11eg": BoardEntry(image="2023_R2_P1"),
        }
    )

    mock_runner = MagicMock(spec=HealthCheckRunner)
    mock_runner.is_running.return_value = False
    mock_runner.cancel_run = AsyncMock(return_value=True)

    mock_scheduler = MagicMock(spec=HealthCheckScheduler)
    mock_scheduler.trigger_schedule = AsyncMock(return_value=[1, 2])

    @asynccontextmanager
    async def _lifespan(_app):
        _app.state.coordinator = mock_client
        _app.state.auth_store = auth_store
        _app.state.catalog = catalog
        _app.state.board_health_store = health_store
        _app.state.board_health_runner = mock_runner
        _app.state.board_health_scheduler = mock_scheduler
        _app.state.bootstrap_token = None
        yield

    original = app.router.lifespan_context
    app.router.lifespan_context = _lifespan

    with TestClient(app) as c:
        loop.run_until_complete(
            auth_store.create_user(username="testuser", password="pw", role="admin")
        )
        c.post("/api/auth/login", json={"username": "testuser", "password": "pw"})
        c.health_store = health_store
        c.mock_runner = mock_runner
        c.mock_scheduler = mock_scheduler
        yield c

    app.router.lifespan_context = original
    loop.run_until_complete(rec.stop())
    loop.close()


def test_get_summary_empty(health_client):
    resp = health_client.get("/api/board-health/summary")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_places"] == 2
    assert data["healthy_count"] == 0
    assert data["untested_count"] == 2
    assert len(data["places"]) == 2

    # Check place tags and catalog default image
    p0 = data["places"][0]
    assert p0["name"] in ("mini2", "tron")
    assert p0["default_image"] == "2023_R2_P1"
    assert p0["last_run"] is None


def test_trigger_run(health_client):
    resp = health_client.post(
        "/api/board-health/runs",
        json={"places": ["mini2"], "image": "2023_R2_P1", "power_down": True},
    )
    assert resp.status_code == 202
    created = resp.json()
    assert len(created) == 1
    assert created[0]["place_name"] == "mini2"
    assert created[0]["status"] == "pending"

    health_client.mock_runner.start_check.assert_called_once()


def test_runs_list_and_detail(health_client):
    loop = asyncio.new_event_loop()
    run = loop.run_until_complete(
        health_client.health_store.create_run(
            place_name="mini2",
            trigger="manual",
            triggered_by="testuser",
        )
    )
    loop.run_until_complete(
        health_client.health_store.finish_run(
            run.id,
            status="passed",
            duration=35.0,
            ip_address="192.168.1.102",
            iiod_reachable=True,
            drivers=["ad9361-phy", "cf-ad9361-lpc"],
            log_output="Boot logs...",
        )
    )
    loop.close()

    # List runs
    resp = health_client.get("/api/board-health/runs")
    assert resp.status_code == 200
    runs = resp.json()
    assert len(runs) >= 1
    assert runs[0]["place_name"] == "mini2"
    assert runs[0]["status"] == "passed"
    assert runs[0]["duration"] == 35.0
    assert runs[0]["drivers"] == ["ad9361-phy", "cf-ad9361-lpc"]

    # Get run detail
    detail_resp = health_client.get(f"/api/board-health/runs/{run.id}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["log_output"] == "Boot logs..."
    assert detail["iiod_reachable"] is True
    assert detail["drivers"] == ["ad9361-phy", "cf-ad9361-lpc"]


def test_cancel_run(health_client):
    resp = health_client.post("/api/board-health/runs/999/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"


def test_schedules_crud(health_client):
    # Create
    resp = health_client.post(
        "/api/board-health/schedules",
        json={
            "name": "Daily Fleet Sanity",
            "description": "Run every morning",
            "cron_expression": "0 6 * * *",
            "places": ["*"],
            "power_down": True,
            "enabled": True,
        },
    )
    assert resp.status_code == 201
    created = resp.json()
    schedule_id = created["id"]
    assert created["name"] == "Daily Fleet Sanity"
    assert created["places"] == ["*"]
    assert created["next_run_at"] is not None

    # List
    list_resp = health_client.get("/api/board-health/schedules")
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    # Get
    get_resp = health_client.get(f"/api/board-health/schedules/{schedule_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["name"] == "Daily Fleet Sanity"

    # Update
    update_resp = health_client.put(
        f"/api/board-health/schedules/{schedule_id}",
        json={"name": "Weekly Fleet Sanity", "enabled": False},
    )
    assert update_resp.status_code == 200
    assert update_resp.json()["name"] == "Weekly Fleet Sanity"
    assert update_resp.json()["enabled"] is False

    # Trigger now
    trigger_resp = health_client.post(f"/api/board-health/schedules/{schedule_id}/trigger")
    assert trigger_resp.status_code == 200
    assert trigger_resp.json()["triggered"] is True

    # Delete
    del_resp = health_client.delete(f"/api/board-health/schedules/{schedule_id}")
    assert del_resp.status_code == 204

    assert health_client.get(f"/api/board-health/schedules/{schedule_id}").status_code == 404


# --- Log endpoints ---


def _mk_run(store, place="mini2", log=None, status=None):
    loop = asyncio.new_event_loop()
    run = loop.run_until_complete(store.create_run(place_name=place, trigger="manual"))
    loop.run_until_complete(store.start_run(run.id))
    if log:
        loop.run_until_complete(store.append_run_log(run.id, log))
    if status:
        loop.run_until_complete(store.finish_run(run.id, status=status, duration=1.0))
    loop.close()
    return run.id


def test_run_log_full_text(health_client):
    rid = _mk_run(health_client.health_store, log="line1\nline2\n", status="passed")
    r = health_client.get(f"/api/board-health/runs/{rid}/log")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text == "line1\nline2\n"
    assert r.headers["x-log-offset"] == str(len("line1\nline2\n"))
    assert r.headers["x-run-status"] == "passed"


def test_run_log_offset_polling(health_client):
    store = health_client.health_store
    rid = _mk_run(store, log="héllo\n")  # non-ASCII: offsets are characters

    r1 = health_client.get(f"/api/board-health/runs/{rid}/log")
    assert r1.text == "héllo\n"
    assert r1.headers["x-run-status"] == "running"
    off = int(r1.headers["x-log-offset"])
    assert off == 6

    r2 = health_client.get(f"/api/board-health/runs/{rid}/log", params={"offset": off})
    assert r2.text == ""
    assert r2.headers["x-log-offset"] == str(off)

    loop = asyncio.new_event_loop()
    loop.run_until_complete(store.append_run_log(rid, "world\n"))
    loop.run_until_complete(store.finish_run(rid, status="failed", duration=2.0))
    loop.close()

    r3 = health_client.get(f"/api/board-health/runs/{rid}/log", params={"offset": off})
    assert r3.text == "world\n"
    assert r3.headers["x-log-offset"] == str(off + 6)
    assert r3.headers["x-run-status"] == "failed"


def test_run_log_offset_past_end_and_missing_run(health_client):
    rid = _mk_run(health_client.health_store, log="abc", status="passed")
    r = health_client.get(f"/api/board-health/runs/{rid}/log", params={"offset": 99})
    assert r.status_code == 200
    assert r.text == ""
    assert r.headers["x-log-offset"] == "3"
    assert health_client.get("/api/board-health/runs/9999/log").status_code == 404
    assert (
        health_client.get(f"/api/board-health/runs/{rid}/log", params={"offset": -1}).status_code
        == 422
    )


def test_run_log_follow_finished_run(health_client):
    rid = _mk_run(health_client.health_store, log="done\n", status="passed")
    r = health_client.get(f"/api/board-health/runs/{rid}/log", params={"follow": "true"})
    assert r.status_code == 200
    assert r.text == "done\n"
    assert r.headers["x-run-status"] == "passed"


def test_run_log_follow_streams_until_finished(health_client, monkeypatch):
    from app.routers import board_health as bh_router

    store = health_client.health_store
    rid = _mk_run(store, log="start\n")
    steps = iter(["more\n", None])

    async def fake_sleep(_s):
        nxt = next(steps)
        if nxt is None:
            await store.finish_run(rid, status="passed", duration=3.0)
        else:
            await store.append_run_log(rid, nxt)

    monkeypatch.setattr(bh_router, "_follow_sleep", fake_sleep)
    r = health_client.get(
        f"/api/board-health/runs/{rid}/log", params={"follow": "true", "offset": 2}
    )
    assert r.status_code == 200
    assert r.text == "art\nmore\n"
    assert r.headers["x-run-status"] == "running"


def test_runs_filter_by_place_and_status(health_client):
    store = health_client.health_store
    _mk_run(store, place="mini2", status="passed")
    _mk_run(store, place="tron", status="failed")
    _mk_run(store, place="tron", status="passed")

    tron = health_client.get("/api/board-health/runs", params={"place": "tron"}).json()
    assert len(tron) == 2
    assert {r["place_name"] for r in tron} == {"tron"}
    assert all("log_output" not in r for r in tron)

    tron_failed = health_client.get(
        "/api/board-health/runs", params={"place": "tron", "status": "failed"}
    ).json()
    assert [r["status"] for r in tron_failed] == ["failed"]


def test_latest_run_for_place(health_client):
    store = health_client.health_store
    _mk_run(store, place="tron", log="first\n", status="failed")
    time.sleep(0.05)
    newest = _mk_run(store, place="tron", log="second\n", status="passed")

    r = health_client.get("/api/board-health/places/tron/latest")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == newest
    assert body["status"] == "passed"
    assert body["log_output"] == "second\n"

    r = health_client.get("/api/board-health/places/tron/latest", params={"include_log": "false"})
    assert "log_output" not in r.json()

    assert health_client.get("/api/board-health/places/mini2/latest").status_code == 404


def test_log_endpoints_accept_bearer_token(health_client):
    loop = asyncio.new_event_loop()
    auth_store = health_client.app.state.auth_store
    user = loop.run_until_complete(auth_store.get_user_by_username("testuser"))
    _meta, token = loop.run_until_complete(auth_store.create_api_token(user.id, name="agent"))
    loop.close()
    rid = _mk_run(health_client.health_store, place="tron", log="via token\n", status="passed")

    health_client.cookies.clear()
    assert health_client.get(f"/api/board-health/runs/{rid}/log").status_code == 401
    hdr = {"Authorization": f"Bearer {token}"}
    r = health_client.get(f"/api/board-health/runs/{rid}/log", headers=hdr)
    assert r.status_code == 200
    assert r.text == "via token\n"
    r = health_client.get("/api/board-health/places/tron/latest", headers=hdr)
    assert r.json()["id"] == rid
