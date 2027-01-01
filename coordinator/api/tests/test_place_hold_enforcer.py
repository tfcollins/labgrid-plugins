"""PlaceHoldEnforcer force-releases places held past their limit."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.models import PlaceModel
from app.places.hold_enforcer import PlaceHoldEnforcer
from app.places.hold_limits import PlaceHoldLimitStore
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder

API_NAME = "web-dashboard"
NOW = 100_000.0


class FakeClient:
    def __init__(self, places: list[PlaceModel], connected: bool = True):
        self._places = {p.name: p for p in places}
        self.connected = connected
        self.released: list[tuple[str, str | None]] = []
        self.fail = False

    def get_places(self):
        return list(self._places.values())

    def get_place(self, name):
        return self._places.get(name)

    async def release_place(self, name, fromuser=None):
        if self.fail:
            raise RuntimeError("coordinator said no")
        self.released.append((name, fromuser))
        self._places[name].acquired = None
        self._places[name].acquired_at = None


class FakeRecorder:
    def __init__(self):
        self.events: list[dict] = []

    async def record_event(self, event_type, **kw):
        self.events.append({"event_type": event_type, **kw})


def _held(name: str, holder: str, hours: float) -> PlaceModel:
    return PlaceModel(name=name, acquired=holder, acquired_at=NOW - hours * 3600)


@pytest_asyncio.fixture
async def env(tmp_path):
    db = str(tmp_path / "h.db")
    rec = Recorder(db)
    await rec.start()
    limits = PlaceHoldLimitStore(db, fallback_default_seconds=8 * 3600)
    acq = PlaceAcquisitionStore(db)

    def make(places, **kw):
        client = FakeClient(places, **kw)
        recorder = FakeRecorder()
        enforcer = PlaceHoldEnforcer(
            client, limits, acq, api_name=API_NAME, recorder=recorder, check_interval=0.01
        )
        return enforcer, client, recorder

    yield make, limits, acq
    await rec.stop()


@pytest.mark.asyncio
async def test_releases_only_places_past_the_default(env):
    make, _limits, _acq = env
    enforcer, client, recorder = make(
        [
            _held("old", "ci-host/runner", 9),
            _held("young", "ci-host/runner", 2),
            PlaceModel(name="free"),
        ]
    )
    assert await enforcer.check_once(now=NOW) == ["old"]
    assert client.released == [("old", "ci-host/runner")]
    assert [e["event_type"] for e in recorder.events] == ["place_auto_released"]
    event = recorder.events[0]
    assert event["place_name"] == "old"
    assert event["user"] == "ci-host/runner"
    assert "9h" in event["details"] and "8h" in event["details"]


@pytest.mark.asyncio
async def test_override_longer_shorter_and_never(env):
    make, limits, _acq = env
    await limits.set_override("soak", 0, updated_by="root")
    await limits.set_override("long", 24 * 3600, updated_by="root")
    await limits.set_override("short", 3600, updated_by="root")
    enforcer, client, _ = make(
        [_held("soak", "a/b", 100), _held("long", "a/b", 9), _held("short", "a/b", 2)]
    )
    assert await enforcer.check_once(now=NOW) == ["short"]


@pytest.mark.asyncio
async def test_default_zero_disables(env):
    make, limits, _acq = env
    await limits.set_default(0, updated_by="root")
    enforcer, client, _ = make([_held("old", "a/b", 500)])
    assert await enforcer.check_once(now=NOW) == []
    assert client.released == []


@pytest.mark.asyncio
async def test_dashboard_hold_released_without_fromuser_and_row_cleared(env):
    make, _limits, acq = env
    from app.auth.store import AuthStore

    user = await AuthStore(acq.db_path).create_user(username="alice", password="pw", role="user")
    await acq.acquire("dash", user.id)
    enforcer, client, _ = make([_held("dash", f"apihost/{API_NAME}", 9)])
    assert await enforcer.check_once(now=NOW) == ["dash"]
    assert client.released == [("dash", None)]
    assert await acq.get("dash") is None


@pytest.mark.asyncio
async def test_skips_when_disconnected(env):
    make, _limits, _acq = env
    enforcer, client, _ = make([_held("old", "a/b", 9)], connected=False)
    assert await enforcer.check_once(now=NOW) == []
    assert client.released == []


@pytest.mark.asyncio
async def test_release_failure_is_not_reported_and_others_continue(env):
    make, _limits, _acq = env
    enforcer, client, recorder = make([_held("old", "a/b", 9)])
    client.fail = True
    assert await enforcer.check_once(now=NOW) == []
    assert recorder.events == []
    client.fail = False
    assert await enforcer.check_once(now=NOW) == ["old"]


@pytest.mark.asyncio
async def test_loop_starts_and_stops(env):
    import asyncio

    make, _limits, _acq = env
    enforcer, client, _ = make([_held("old", "a/b", 9)])
    enforcer.start()
    for _ in range(100):
        if client.released:
            break
        await asyncio.sleep(0.01)
    await enforcer.stop()
    assert [name for name, _ in client.released] == ["old"]
