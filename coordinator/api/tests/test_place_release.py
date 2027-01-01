"""release_hold releases one particular hold and nothing else."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.auth.store import AuthStore
from app.models import PlaceModel
from app.places.release import is_api_identity, release_graced_hold, release_hold
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder


class Client:
    def __init__(self, place: PlaceModel):
        self.place = place
        self.calls: list[tuple[str, str | None]] = []
        self.ignore = False
        self.connected = True

    def get_place(self, name):
        return self.place.model_copy() if self.place.name == name else None

    async def release_place(self, name, fromuser=None):
        self.calls.append((name, fromuser))
        if self.ignore or (fromuser and self.place.acquired != fromuser):
            return
        self.place.acquired = None
        self.place.acquired_at = None


@pytest_asyncio.fixture
async def acq(tmp_path):
    db = str(tmp_path / "h.db")
    rec = Recorder(db)
    await rec.start()
    yield PlaceAcquisitionStore(db)
    await rec.stop()


def test_is_api_identity():
    assert is_api_identity("host/web-dashboard", "web-dashboard")
    assert is_api_identity("web-dashboard", "web-dashboard")
    assert not is_api_identity("host/not-web-dashboard", "web-dashboard")
    assert not is_api_identity(None, "web-dashboard")


@pytest.mark.asyncio
async def test_releases_the_named_holder(acq):
    client = Client(PlaceModel(name="p", acquired="ci/a", acquired_at=100.0))
    assert await release_hold(client, acq, "p", holder="ci/a", acquired_at=100.0) is True
    assert client.calls == [("p", "ci/a")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "place",
    [
        PlaceModel(name="p", acquired="ci/b", acquired_at=100.0),
        PlaceModel(name="p", acquired="ci/a", acquired_at=250.0),
        PlaceModel(name="p"),
        PlaceModel(name="other", acquired="ci/a", acquired_at=100.0),
    ],
    ids=["other holder", "same holder, later hold", "free", "no such place"],
)
async def test_a_different_hold_is_left_alone(acq, place):
    client = Client(place)
    assert await release_hold(client, acq, "p", holder="ci/a", acquired_at=100.0) is False
    assert client.calls == []


@pytest.mark.asyncio
async def test_without_acquired_at_any_hold_by_that_holder_counts(acq):
    client = Client(PlaceModel(name="p", acquired="ci/a", acquired_at=250.0))
    assert await release_hold(client, acq, "p", holder="ci/a") is True


@pytest.mark.asyncio
async def test_an_acquire_waits_for_a_release_that_is_in_flight(acq):
    """Both take the place's lock, so the release cannot delete a newer record."""
    import asyncio

    client = Client(PlaceModel(name="p", acquired="ci/a", acquired_at=100.0))
    original = client.release_place
    sent, finish = asyncio.Event(), asyncio.Event()

    async def slow_release(name, fromuser=None):
        sent.set()
        await finish.wait()
        await original(name, fromuser=fromuser)

    client.release_place = slow_release
    task = asyncio.create_task(release_hold(client, acq, "p", holder="ci/a"))
    await sent.wait()
    assert acq.lock("p").locked()
    assert not acq.lock("other").locked()
    finish.set()
    assert await task is True
    assert not acq.lock("p").locked()


@pytest.mark.asyncio
async def test_lock_is_freed_when_the_release_fails(acq):
    client = Client(PlaceModel(name="p", acquired="ci/a", acquired_at=100.0))
    client.ignore = True
    with pytest.raises(RuntimeError):
        await release_hold(client, acq, "p", holder="ci/a")
    assert not acq.lock("p").locked()


@pytest.mark.asyncio
async def test_released_although_the_answer_never_arrived(acq):
    """labgrid released the place but the reply timed out: not an error."""
    auth = AuthStore(acq.db_path)
    alice = await auth.create_user(username="alice", password="pw", role="user")
    await acq.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired="host/web-dashboard", acquired_at=100.0))
    original = client.release_place

    async def release_then_time_out(name, fromuser=None):
        await original(name, fromuser=fromuser)
        raise TimeoutError

    client.release_place = release_then_time_out
    assert await release_hold(client, acq, "p", holder="host/web-dashboard") is True
    assert await acq.get("p") is None


@pytest.mark.asyncio
async def test_no_answer_and_still_held_is_an_error_that_says_so(acq, monkeypatch):
    import asyncio

    from app.places import release

    monkeypatch.setattr(release, "RELEASE_TIMEOUT", 0.05)
    client = Client(PlaceModel(name="p", acquired="ci/a", acquired_at=100.0))

    async def never(name, fromuser=None):
        await asyncio.sleep(3600)

    client.release_place = never
    with pytest.raises(RuntimeError, match="did not answer"):
        await release_hold(client, acq, "p", holder="ci/a")


@pytest.mark.asyncio
async def test_failed_request_with_the_place_unknown_is_not_taken_for_a_release(acq):
    """While reconnecting the cache is empty; that says nothing about the hold."""
    auth = AuthStore(acq.db_path)
    alice = await auth.create_user(username="alice", password="pw", role="user")
    await acq.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired="host/web-dashboard", acquired_at=100.0))

    async def connection_lost(name, fromuser=None):
        client.place = PlaceModel(name="elsewhere")
        raise RuntimeError("stream closed")

    client.release_place = connection_lost
    with pytest.raises(RuntimeError, match="stream closed"):
        await release_hold(client, acq, "p", holder="host/web-dashboard")
    assert (await acq.get("p")).user_id == alice.id


@pytest.mark.asyncio
async def test_record_is_kept_and_an_error_raised_when_labgrid_does_not_release(acq):
    auth = AuthStore(acq.db_path)
    alice = await auth.create_user(username="alice", password="pw", role="user")
    await acq.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired="host/web-dashboard", acquired_at=100.0))
    client.ignore = True
    with pytest.raises(RuntimeError):
        await release_hold(client, acq, "p", holder="host/web-dashboard")
    assert (await acq.get("p")).user_id == alice.id


# --- console grace expiry -------------------------------------------------

DASH = "host/web-dashboard"


async def _dashboard_hold(acq, username="alice"):
    user = await AuthStore(acq.db_path).create_user(username=username, password="pw", role="user")
    record = await acq.acquire("p", user.id)
    return user, (record.user_id, record.acquired_at)


@pytest.mark.asyncio
async def test_grace_expiry_releases_the_hold_the_console_belonged_to(acq):
    _alice, hold = await _dashboard_hold(acq)
    client = Client(PlaceModel(name="p", acquired=DASH, acquired_at=100.0))
    assert await release_graced_hold(client, acq, "p", api_name="web-dashboard", hold=hold) is True
    assert client.calls == [("p", DASH)]
    assert await acq.get("p") is None


@pytest.mark.asyncio
async def test_grace_expiry_leaves_the_next_dashboard_user_alone(acq):
    """alice closed her console and released; bob acquired within the minute."""
    alice, hold = await _dashboard_hold(acq)
    await acq.release("p", user_id=alice.id)
    bob = await AuthStore(acq.db_path).create_user(username="bob", password="pw", role="user")
    await acq.acquire("p", bob.id)
    client = Client(PlaceModel(name="p", acquired=DASH, acquired_at=200.0))

    assert await release_graced_hold(client, acq, "p", api_name="web-dashboard", hold=hold) is False
    assert client.calls == []
    assert (await acq.get("p")).user_id == bob.id


@pytest.mark.asyncio
async def test_grace_expiry_leaves_the_same_user_s_later_hold_alone(acq):
    import asyncio

    alice, hold = await _dashboard_hold(acq)
    await acq.release("p", user_id=alice.id)
    await asyncio.sleep(0.01)
    await acq.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired=DASH, acquired_at=200.0))
    assert await release_graced_hold(client, acq, "p", api_name="web-dashboard", hold=hold) is False
    assert client.calls == []
    assert await acq.get("p") is not None


@pytest.mark.asyncio
async def test_grace_expiry_never_releases_an_outside_holder(acq):
    """The dashboard lost its lock and a CI job holds the place: drop the record only."""
    _alice, hold = await _dashboard_hold(acq)
    client = Client(PlaceModel(name="p", acquired="ci-host/runner", acquired_at=100.0))
    assert await release_graced_hold(client, acq, "p", api_name="web-dashboard", hold=hold) is False
    assert client.calls == []
    assert client.place.acquired == "ci-host/runner"
    assert await acq.get("p") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["disconnected", "unknown place"])
async def test_grace_expiry_does_nothing_while_the_place_is_not_known(acq, state):
    alice, hold = await _dashboard_hold(acq)
    client = Client(PlaceModel(name="p", acquired=DASH, acquired_at=100.0))
    if state == "disconnected":
        client.connected = False
    else:
        client.place = PlaceModel(name="elsewhere")
    assert await release_graced_hold(client, acq, "p", api_name="web-dashboard", hold=hold) is False
    assert client.calls == []
    assert (await acq.get("p")).user_id == alice.id


@pytest.mark.asyncio
async def test_grace_expiry_without_a_known_hold_releases_nothing(acq):
    await _dashboard_hold(acq)
    client = Client(PlaceModel(name="p", acquired=DASH, acquired_at=100.0))
    assert await release_graced_hold(client, acq, "p", api_name="web-dashboard", hold=None) is False
    assert client.calls == []
