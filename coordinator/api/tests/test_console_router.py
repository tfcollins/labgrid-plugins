import asyncio
import threading
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.auth.store import AuthStore
from app.console.manager import ConsoleManager
from app.models import ResourceModel
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder
from app.recordings.store import RecordingStore


@pytest.fixture
def echo_server():
    """Start an asyncio echo server in a background thread."""
    started = threading.Event()
    holder = {}
    loop_holder = {}

    def run():
        loop = asyncio.new_event_loop()
        loop_holder["loop"] = loop
        asyncio.set_event_loop(loop)

        async def handle(reader, writer):
            while True:
                d = await reader.read(4096)
                if not d:
                    break
                writer.write(d)
                await writer.drain()
            writer.close()

        async def main():
            srv = await asyncio.start_server(handle, "127.0.0.1", 0)
            holder["host"], holder["port"] = srv.sockets[0].getsockname()[:2]
            holder["server"] = srv
            started.set()
            try:
                async with srv:
                    await srv.serve_forever()
            except asyncio.CancelledError:
                pass

        try:
            loop.run_until_complete(main())
        except Exception:
            pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    started.wait(2.0)
    yield holder["host"], holder["port"]
    try:
        loop_holder["loop"].call_soon_threadsafe(holder["server"].close)
    except Exception:
        pass


@pytest.fixture
def console_app(tmp_path, echo_server, mock_client_with_data, monkeypatch):
    from app.config import settings as _cfg
    from app.main import app, make_on_session_dropped

    db = str(tmp_path / "h.db")
    loop = asyncio.new_event_loop()
    rec = Recorder(db)
    loop.run_until_complete(rec.start())
    auth = AuthStore(db)
    pacq = PlaceAcquisitionStore(db)
    rec_store = RecordingStore(db)
    cmgr = ConsoleManager(grace_seconds=0.2)
    from app.routers import console as console_router

    monkeypatch.setattr(console_router, "HOLD_CHECK_INTERVAL", 0.05)
    cmgr.on_session_dropped = make_on_session_dropped(rec_store)

    # Point recordings_dir at a writable tmp location
    _orig_recordings_dir = _cfg.recordings_dir
    _cfg.recordings_dir = str(tmp_path / "recordings")

    host, port = echo_server
    # Add a NetworkSerialPort resource and matching match on the place
    mock_client_with_data._resources.append(
        ResourceModel(
            exporter="lab1-host",
            group="VCU118_AD9081",
            cls="NetworkSerialPort",
            name="NetworkSerialPort",
            params={"host": host, "port": port},
            avail=True,
            # labgrid marks a resource with the place that acquired it...
            acquired="vcu118-lab1",
        )
    )
    # ...and lists it among the resources of that place's current hold.
    mock_client_with_data._places["vcu118-lab1"].acquired_resources = [list(PORT_PATH)]
    # Ensure the place's match covers cls="*" (already does in fixture).

    @asynccontextmanager
    async def _lifespan(_app):
        _app.state.coordinator = mock_client_with_data
        _app.state.recorder = rec
        _app.state.auth_store = auth
        _app.state.place_acq_store = pacq
        _app.state.console_manager = cmgr
        _app.state.recording_store = rec_store
        _app.state.bootstrap_token = None
        yield

    original = app.router.lifespan_context
    app.router.lifespan_context = _lifespan
    with TestClient(app) as c:

        def login(username, role="user"):
            loop.run_until_complete(auth.create_user(username=username, password="pw", role=role))
            c.post("/api/auth/login", json={"username": username, "password": "pw"})

        c.login = login
        c.loop = loop
        c.acq_store = pacq
        c.cmgr = cmgr
        c.rec_store = rec_store
        yield c
    app.router.lifespan_context = original
    _cfg.recordings_dir = _orig_recordings_dir
    loop.run_until_complete(cmgr.shutdown())
    loop.run_until_complete(rec.stop())
    loop.close()


PORT_PATH = ("lab1-host", "VCU118_AD9081", "NetworkSerialPort", "NetworkSerialPort")


def _dashboard_holds_the_place(c, place="vcu118-lab1"):
    """The dashboard's own labgrid session has the lock, as after a real acquire."""
    import time

    from tests.conftest import API_HOLDER

    c.app.state.coordinator._places[place].acquired = API_HOLDER
    c.app.state.coordinator._places[place].acquired_at = time.time()


def test_ws_unauthenticated_rejected(console_app):
    c = console_app
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/api/places/vcu118-lab1/resources/NetworkSerialPort/console"):
            pass


def test_ws_non_owner_rejected(console_app):
    c = console_app
    c.login("alice")
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/api/places/vcu118-lab1/resources/NetworkSerialPort/console"):
            pass


def test_ws_owner_can_connect_and_echo(console_app):
    c = console_app
    c.login("alice")
    # Lookup alice in auth store
    from app.auth.store import AuthStore as _AS

    alice = c.loop.run_until_complete(_AS(c.acq_store.db_path).get_user_by_username("alice"))
    c.loop.run_until_complete(c.acq_store.acquire("vcu118-lab1", alice.id))
    _dashboard_holds_the_place(c)

    with c.websocket_connect("/api/places/vcu118-lab1/resources/NetworkSerialPort/console") as ws:
        ws.send_bytes(b"hello")
        import time

        time.sleep(0.1)
        data = ws.receive_bytes()
        assert b"hello" in data


def test_owner_session_creates_and_finalizes_recording(console_app):
    c = console_app
    c.login("alice")
    from app.auth.store import AuthStore as _AS

    alice = c.loop.run_until_complete(_AS(c.acq_store.db_path).get_user_by_username("alice"))
    c.loop.run_until_complete(c.acq_store.acquire("vcu118-lab1", alice.id))
    _dashboard_holds_the_place(c)

    with c.websocket_connect("/api/places/vcu118-lab1/resources/NetworkSerialPort/console") as ws:
        ws.send_bytes(b"hi")
        import time

        time.sleep(0.1)
        ws.receive_bytes()

    # Allow grace to fire (fixture grace=0.2s)
    import time as _t

    _t.sleep(0.5)

    recs = c.loop.run_until_complete(c.rec_store.list())
    assert len(recs) >= 1
    rec = recs[0]
    assert rec.place_name == "vcu118-lab1"
    assert rec.resource_name == "NetworkSerialPort"
    assert rec.byte_count > 0
    assert rec.ended_at is not None
    assert rec.terminated_reason == "grace_timeout"


# --- the console is bound to the hold it was opened under --------------------

URL = "/api/places/vcu118-lab1/resources/NetworkSerialPort/console"
PLACE = "vcu118-lab1"


def _user(c, username):
    return c.loop.run_until_complete(AuthStore(c.acq_store.db_path).get_user_by_username(username))


def _place(c):
    return c.app.state.coordinator._places[PLACE]


def _dashboard_hold(c, username):
    """*username* holds the place through the dashboard: record plus labgrid lock."""
    c.loop.run_until_complete(c.acq_store.acquire(PLACE, _user(c, username).id))
    _dashboard_holds_the_place(c, PLACE)


def _end_hold(c, new_holder=None):
    """The dashboard's hold ends; optionally someone outside acquires the place."""
    import time

    c.loop.run_until_complete(c.acq_store.force_release(PLACE))
    _place(c).acquired = new_holder
    _place(c).acquired_at = time.time() if new_holder else None


def _wait_until(condition, seconds=3.0):
    import time

    deadline = time.time() + seconds
    while not condition() and time.time() < deadline:
        time.sleep(0.02)
    return condition()


def _expect_close(ws, code=None, seconds=5.0):
    """The server closes *ws*; fail (rather than hang) if it does not."""
    result = {}

    def receive():
        try:
            result["data"] = ws.receive_bytes()
        except WebSocketDisconnect as e:
            result["closed"] = e
        except Exception as e:  # pragma: no cover - reported below
            result["error"] = e

    t = threading.Thread(target=receive, daemon=True)
    t.start()
    t.join(seconds)
    if "closed" not in result:
        pytest.fail(f"the console was not closed within {seconds}s: {result or 'still open'}")
    if code is not None:
        assert result["closed"].code == code
    return result["closed"]


def _refused(c, url):
    """Opening *url* is refused with the "forbidden" code."""
    with pytest.raises(WebSocketDisconnect) as refused:
        with c.websocket_connect(url):
            pass
    assert refused.value.code == 4403


def _session_closed(c):
    session = c.cmgr.get(PLACE, "NetworkSerialPort")
    return session is None or session.is_closed


def _echo(ws, payload):
    import time

    ws.send_bytes(payload)
    time.sleep(0.1)
    return ws.receive_bytes()


@pytest.mark.parametrize("holder", ["ci-host/runner", None], ids=["held by CI", "free"])
def test_leftover_record_does_not_open_the_console(console_app, holder):
    """An ownership record whose hold has ended must not authorise anything."""
    c = console_app
    c.login("alice")
    c.loop.run_until_complete(c.acq_store.acquire(PLACE, _user(c, "alice").id))
    _place(c).acquired = holder

    _refused(c, URL)
    assert c.cmgr.get(PLACE, "NetworkSerialPort") is None
    assert c.loop.run_until_complete(c.rec_store.list()) == []


def test_console_is_refused_while_the_place_cannot_be_checked(console_app):
    """Reconnecting to the coordinator: not knowing is not a yes."""
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    c.app.state.coordinator._connected = False
    _refused(c, URL)


def test_another_user_s_hold_does_not_open_the_console(console_app):
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    c.post("/api/auth/logout")
    c.login("rooty", role="admin")
    _refused(c, URL)


@pytest.mark.parametrize("new_holder", ["ci-host/runner", None], ids=["taken by CI", "released"])
def test_open_console_is_closed_when_the_hold_ends(console_app, new_holder):
    """Released, force-released or auto-released: the serial port goes with the hold."""
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    with c.websocket_connect(URL) as ws:
        assert b"hello" in _echo(ws, b"hello")
        _end_hold(c, new_holder=new_holder)
        _expect_close(ws, code=4403)
    assert _session_closed(c)
    # The recording ends with the hold, and says why.
    (recording,) = c.loop.run_until_complete(c.rec_store.list())
    assert _wait_until(
        lambda: c.loop.run_until_complete(c.rec_store.get(recording.id)).ended_at is not None
    )
    assert (
        c.loop.run_until_complete(c.rec_store.get(recording.id)).terminated_reason == "hold_ended"
    )


def test_open_console_is_closed_when_the_next_dashboard_user_holds_the_place(console_app):
    """Every dashboard hold has the same labgrid holder; the record tells them apart."""
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    bob = c.loop.run_until_complete(
        AuthStore(c.acq_store.db_path).create_user(username="bob", password="pw", role="user")
    )
    with c.websocket_connect(URL) as ws:
        _echo(ws, b"hello")
        c.loop.run_until_complete(c.acq_store.force_release(PLACE))
        c.loop.run_until_complete(c.acq_store.acquire(PLACE, bob.id))
        _expect_close(ws, code=4403)


def test_open_console_survives_while_its_hold_lasts(console_app):
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    with c.websocket_connect(URL) as ws:
        import time

        time.sleep(0.4)  # several hold checks
        assert b"still-here" in _echo(ws, b"still-here")
        # Edits to the place (tags, comment) do not end the hold.
        _place(c).comment = "edited"
        time.sleep(0.2)
        assert b"and-now" in _echo(ws, b"and-now")


def test_open_console_rides_out_a_short_coordinator_reconnect(console_app, monkeypatch):
    from app.routers import console as console_router

    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    with c.websocket_connect(URL) as ws:
        import time

        c.app.state.coordinator._connected = False
        time.sleep(0.3)
        assert b"blip" in _echo(ws, b"blip")
        c.app.state.coordinator._connected = True
        time.sleep(0.2)
        assert b"back" in _echo(ws, b"back")

        # ...but not an outage without end. The hold itself may be fine, so
        # the client is told to try again rather than that it is forbidden.
        monkeypatch.setattr(console_router, "HOLD_UNKNOWN_GRACE", 0.2)
        c.app.state.coordinator._connected = False
        _expect_close(ws, code=1013)
    (recording,) = c.loop.run_until_complete(c.rec_store.list())
    assert _wait_until(
        lambda: c.loop.run_until_complete(c.rec_store.get(recording.id)).ended_at is not None
    )
    reason = c.loop.run_until_complete(c.rec_store.get(recording.id)).terminated_reason
    assert reason == "hold_unverified"


def test_next_holder_gets_a_console_session_and_recording_of_their_own(console_app):
    """bob is not attached to a session alice opened, nor recorded into her file."""
    c = console_app
    c.cmgr.grace_seconds = 30
    c.login("alice")
    _dashboard_hold(c, "alice")
    with c.websocket_connect(URL) as ws:
        _echo(ws, b"alice-was-here")

    _end_hold(c)
    c.post("/api/auth/logout")
    c.login("bob")
    _dashboard_hold(c, "bob")
    with c.websocket_connect(URL) as ws:
        assert b"bob-secret" in _echo(ws, b"bob-secret")

    c.loop.run_until_complete(c.cmgr.shutdown())
    alice, bob = _user(c, "alice"), _user(c, "bob")
    recordings = c.loop.run_until_complete(c.rec_store.list())
    by_user = {r.user_id: open(r.file_path, "rb").read() for r in recordings}
    assert set(by_user) == {alice.id, bob.id}
    assert b"bob-secret" not in by_user[alice.id]
    assert b"bob-secret" in by_user[bob.id]


def test_next_holder_connecting_at_once_replaces_the_old_session(console_app, monkeypatch):
    """bob connects before alice's console has noticed that her hold is over."""
    import time

    from app.routers import console as console_router

    monkeypatch.setattr(console_router, "HOLD_CHECK_INTERVAL", 30)
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    with c.websocket_connect(URL) as alice_ws:
        _echo(alice_ws, b"alice-was-here")
        alice_session = c.cmgr.get(PLACE, "NetworkSerialPort")

        _end_hold(c)
        c.post("/api/auth/logout")
        c.login("bob")
        _dashboard_hold(c, "bob")
        with c.websocket_connect(URL) as bob_ws:
            # alice is cut off, not left sharing the port with bob.
            _expect_close(alice_ws, code=4403)
            assert alice_session.is_closed
            bob_session = c.cmgr.get(PLACE, "NetworkSerialPort")
            assert bob_session is not alice_session
            assert b"bob-secret" in _echo(bob_ws, b"bob-secret")

            # alice's handler has finished; its cleanup and its grace timer
            # (0.2 s in this fixture) leave bob's session alone.
            time.sleep(0.6)
            assert c.cmgr.get(PLACE, "NetworkSerialPort") is bob_session
            assert b"still-bob" in _echo(bob_ws, b"still-bob")

    c.loop.run_until_complete(c.cmgr.shutdown())
    alice, bob = _user(c, "alice"), _user(c, "bob")
    recordings = c.loop.run_until_complete(c.rec_store.list())
    by_user = {r.user_id: open(r.file_path, "rb").read() for r in recordings}
    assert set(by_user) == {alice.id, bob.id}
    assert b"bob-secret" not in by_user[alice.id]


# --- the serial port has to belong to the place that is held -----------------

OTHER = "rpi-lab1"
OTHER_URL = f"/api/places/{OTHER}/resources/NetworkSerialPort/console"


@pytest.mark.parametrize("with_match", [False, True], ids=["no match", "match added"])
def test_hold_on_one_place_does_not_open_another_place_s_serial_port(console_app, with_match):
    """The port in this fixture is acquired by vcu118-lab1, which a CI job holds."""
    from app.models import ResourceMatchModel

    c = console_app
    c.login("mallory")
    _place(c).acquired = "ci-host/runner"
    other = c.app.state.coordinator._places[OTHER]
    c.loop.run_until_complete(c.acq_store.acquire(OTHER, _user(c, "mallory").id))
    _dashboard_holds_the_place(c, OTHER)
    if with_match:
        other.matches = [ResourceMatchModel(exporter="lab1-host", group="VCU118_AD9081", cls="*")]

    _refused(c, OTHER_URL)
    assert c.cmgr.get(OTHER, "NetworkSerialPort") is None
    assert c.loop.run_until_complete(c.rec_store.list()) == []


def test_port_the_place_has_not_acquired_is_refused_even_when_it_matches(console_app):
    """Match patterns can be edited by anyone and acquire nothing."""
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    c.app.state.coordinator._resources[-1].acquired = None
    _refused(c, URL)


def test_repeated_acquire_by_the_holder_keeps_the_console_open(console_app):
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    with c.websocket_connect(URL) as ws:
        import time

        _echo(ws, b"hello")
        assert c.post(f"/api/places/{PLACE}/acquire").status_code == 200
        time.sleep(0.3)
        assert b"same-hold" in _echo(ws, b"same-hold")


def test_hold_that_ended_while_the_console_was_being_attached_is_noticed_at_once(
    console_app, monkeypatch
):
    """The first check after attaching does not wait for the check interval."""
    from app.console.hold import HoldState
    from app.routers import console as console_router

    monkeypatch.setattr(console_router, "HOLD_CHECK_INTERVAL", 30)
    real = console_router.hold_state
    calls = []

    async def ended_after_the_door(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return await real(*args, **kwargs)
        return HoldState.ENDED, None

    monkeypatch.setattr(console_router, "hold_state", ended_after_the_door)
    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    with c.websocket_connect(URL) as ws:
        _expect_close(ws, code=4403, seconds=3)


def test_recreating_a_held_place_does_not_open_its_serial_port(console_app):
    """Deleting a place does not release its resources: the port keeps the old
    place's name on it, and a new place of that name has acquired nothing."""
    c = console_app
    _place(c).acquired = "ci-host/runner"
    c.login("mallory")

    coord = c.app.state.coordinator
    c.loop.run_until_complete(coord.delete_place(PLACE))
    assert c.post("/api/places", json={"name": PLACE}).status_code == 201
    assert c.post(f"/api/places/{PLACE}/acquire").status_code == 200
    port = c.app.state.coordinator._resources[-1]
    assert port.acquired == PLACE and _place(c).acquired_resources == []

    _refused(c, URL)
    assert c.cmgr.get(PLACE, "NetworkSerialPort") is None
    assert c.loop.run_until_complete(c.rec_store.list()) == []


def test_session_of_another_hold_is_never_joined(console_app, monkeypatch):
    """A session that turns up under this place's name but belongs to another
    hold is not handed to this user, and is left as it was."""

    class SomeoneElses:
        is_closed = False
        hold = (999, 1.0)
        drop_reason = None
        recorder = None

        async def run(self, _ws):  # pragma: no cover - must not be reached
            raise AssertionError("joined a session of another hold")

    theirs = SomeoneElses()

    async def get_or_create(*_args, **_kwargs):
        return theirs

    c = console_app
    c.login("alice")
    _dashboard_hold(c, "alice")
    monkeypatch.setattr(c.cmgr, "get_or_create", get_or_create)

    with pytest.raises(WebSocketDisconnect) as refused:
        with c.websocket_connect(URL):
            pass
    assert refused.value.code == 1013
    assert theirs.hold == (999, 1.0)
    (recording,) = c.loop.run_until_complete(c.rec_store.list())
    assert recording.ended_at is not None and recording.terminated_reason == "error"
