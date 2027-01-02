"""hold_state and serial_port_of: the two facts a console session is allowed on."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.auth.store import AuthStore
from app.console.hold import HoldState, hold_state
from app.console.manager import ConsoleManager
from app.models import PlaceModel, ResourceMatchModel, ResourceModel
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder
from app.routers.console import serial_port_of

API = "web-dashboard"
DASH = f"host/{API}"


class Client:
    def __init__(self, place: PlaceModel | None, resources=()):
        self.place = place
        self.resources = list(resources)
        self.connected = True

    def get_place(self, name):
        return self.place if self.place is not None and self.place.name == name else None

    def get_resources(self):
        return self.resources


@pytest_asyncio.fixture
async def env(tmp_path):
    db = str(tmp_path / "h.db")
    rec = Recorder(db)
    await rec.start()
    store = PlaceAcquisitionStore(db)
    auth = AuthStore(db)
    alice = await auth.create_user(username="alice", password="pw", role="user")
    bob = await auth.create_user(username="bob", password="pw", role="user")
    yield store, alice, bob
    await rec.stop()


@pytest.mark.asyncio
async def test_valid_hold_and_its_token(env):
    store, alice, _bob = env
    record = await store.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired=DASH))
    token = (alice.id, record.acquired_at)
    assert await hold_state(store, client, API, "p", user_id=alice.id) == (HoldState.VALID, token)
    assert await hold_state(store, client, API, "p", token=token) == (HoldState.VALID, token)


@pytest.mark.asyncio
async def test_no_record_is_ended(env):
    store, alice, _bob = env
    client = Client(PlaceModel(name="p", acquired=DASH))
    assert (await hold_state(store, client, API, "p", user_id=alice.id))[0] is HoldState.ENDED


@pytest.mark.asyncio
async def test_someone_else_s_record_is_ended(env):
    store, alice, bob = env
    await store.acquire("p", bob.id)
    client = Client(PlaceModel(name="p", acquired=DASH))
    assert await hold_state(store, client, API, "p", user_id=alice.id) == (HoldState.ENDED, None)


@pytest.mark.asyncio
async def test_a_later_hold_by_the_same_user_is_a_different_hold(env):
    import asyncio

    store, alice, _bob = env
    first = await store.acquire("p", alice.id)
    await store.force_release("p")
    await asyncio.sleep(0.01)
    await store.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired=DASH))
    old = (alice.id, first.acquired_at)
    assert await hold_state(store, client, API, "p", token=old) == (HoldState.ENDED, None)


@pytest.mark.asyncio
async def test_acquiring_again_keeps_the_same_hold(env):
    store, alice, _bob = env
    first = await store.acquire("p", alice.id)
    again = await store.acquire("p", alice.id)
    assert again.acquired_at == first.acquired_at


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", [None, "ci-host/runner", "host/not-web-dashboard"])
async def test_record_without_the_dashboard_s_lock_is_ended(env, holder):
    store, alice, _bob = env
    await store.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired=holder))
    assert await hold_state(store, client, API, "p", user_id=alice.id) == (HoldState.ENDED, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["disconnected", "place not in view"])
async def test_not_being_able_to_tell_is_unknown_not_valid(env, why):
    store, alice, _bob = env
    await store.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired=DASH))
    if why == "disconnected":
        client.connected = False
    else:
        client.place = None
    assert (await hold_state(store, client, API, "p", user_id=alice.id))[0] is HoldState.UNKNOWN


@pytest.mark.asyncio
async def test_asking_about_nobody_in_particular_is_an_error(env):
    store, alice, _bob = env
    await store.acquire("p", alice.id)
    client = Client(PlaceModel(name="p", acquired=DASH))
    with pytest.raises(ValueError):
        await hold_state(store, client, API, "p")


# --- serial_port_of ----------------------------------------------------------


def _port(name="tty", *, acquired, exporter="exp", group="grp", cls="NetworkSerialPort"):
    return ResourceModel(
        exporter=exporter, group=group, cls=cls, name=name, acquired=acquired, avail=True
    )


def _holding(name, *ports, **fields):
    """A place whose current hold has acquired *ports*."""
    paths = [[p.exporter, p.group, p.cls, p.name] for p in ports]
    return PlaceModel(name=name, acquired_resources=paths, **fields)


def test_port_acquired_by_the_place_is_found_by_its_name():
    port = _port(acquired="p")
    assert serial_port_of(Client(_holding("p", port), [port]), "p", "tty") is port


def test_port_acquired_by_another_place_is_not_found():
    port = _port(acquired="q")
    assert serial_port_of(Client(PlaceModel(name="p"), [port]), "p", "tty") is None


def test_port_nobody_has_acquired_is_not_found_even_if_the_place_matches_it():
    place = PlaceModel(name="p", matches=[ResourceMatchModel(exporter="*", group="*", cls="*")])
    assert serial_port_of(Client(place, [_port(acquired=None)]), "p", "tty") is None


def test_port_marked_with_the_place_s_name_but_not_part_of_its_hold_is_not_found():
    """A place deleted while held leaves its name on the port; a new place of
    that name has not acquired it."""
    port = _port(acquired="p")
    assert serial_port_of(Client(PlaceModel(name="p"), [port]), "p", "tty") is None


def test_port_listed_for_the_hold_but_marked_for_another_place_is_not_found():
    port = _port(acquired="q")
    assert serial_port_of(Client(_holding("p", port), [port]), "p", "tty") is None


def test_place_named_like_labgrid_s_broken_mark_owns_nothing():
    port = _port(acquired="<broken>")
    assert serial_port_of(Client(PlaceModel(name="<broken>"), [port]), "<broken>", "tty") is None


def test_only_serial_ports_are_found():
    port = _port(acquired="p", cls="NetworkPowerPort")
    assert serial_port_of(Client(_holding("p", port), [port]), "p", "tty") is None


def test_unknown_place_has_no_ports():
    assert serial_port_of(Client(None, [_port(acquired="p")]), "p", "tty") is None


def test_renamed_port_is_found_by_either_name_and_the_rename_wins():
    first = _port("tty", acquired="p", group="a")
    second = _port("tty", acquired="p", group="b")
    place = _holding(
        "p",
        first,
        second,
        matches=[
            ResourceMatchModel(exporter="exp", group="a", cls="*"),
            ResourceMatchModel(exporter="exp", group="b", cls="*", rename="second"),
        ],
    )
    client = Client(place, [first, second])
    assert serial_port_of(client, "p", "second") is second
    assert serial_port_of(client, "p", "tty") is first
    assert serial_port_of(client, "p", "third") is None


# --- ConsoleManager.drop(only=...) -------------------------------------------


class _Session:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_drop_only_leaves_a_newer_session_alone():
    m = ConsoleManager()
    old, new = _Session(), _Session()
    m._sessions[("p", "r")] = new
    await m.drop("p", "r", only=old)
    assert m.get("p", "r") is new and not new.closed
    await m.drop("p", "r", only=new)
    assert m.get("p", "r") is None and new.closed
