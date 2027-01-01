"""release_hold releases one particular hold and nothing else."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.auth.store import AuthStore
from app.models import PlaceModel
from app.places.release import is_api_identity, release_hold
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder


class Client:
    def __init__(self, place: PlaceModel):
        self.place = place
        self.calls: list[tuple[str, str | None]] = []
        self.ignore = False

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
async def test_ownership_record_of_a_later_hold_survives(acq):
    """A user who acquires while the release is in flight keeps their record."""
    auth = AuthStore(acq.db_path)
    bob = await auth.create_user(username="bob", password="pw", role="user")
    place = PlaceModel(name="p", acquired="ci/a", acquired_at=100.0)
    client = Client(place)
    original = client.release_place

    async def release_then_bob_acquires(name, fromuser=None):
        await original(name, fromuser=fromuser)
        await acq.acquire("p", bob.id)

    client.release_place = release_then_bob_acquires
    assert await release_hold(client, acq, "p", holder="ci/a", acquired_at=100.0) is True
    assert (await acq.get("p")).user_id == bob.id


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
