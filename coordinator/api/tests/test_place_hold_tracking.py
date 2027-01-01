"""CoordinatorClient records when the current holder acquired each place."""

from __future__ import annotations

import asyncio

from labgrid.remote.generated import labgrid_coordinator_pb2

from app.grpc_client import CoordinatorClient


def _make_client() -> CoordinatorClient:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    return CoordinatorClient(address="127.0.0.1:0")


def _push(client: CoordinatorClient, name: str, *, acquired: str | None, changed: float, **kw):
    msg = labgrid_coordinator_pb2.Place(name=name, changed=changed, created=1.0, **kw)
    if acquired is not None:
        msg.acquired = acquired
    client._on_place_changed(msg)


def test_free_place_has_no_acquired_at():
    client = _make_client()
    _push(client, "p1", acquired=None, changed=100.0)
    assert client.get_place("p1").acquired_at is None


def test_acquire_sets_acquired_at_from_changed():
    client = _make_client()
    _push(client, "p1", acquired=None, changed=100.0)
    _push(client, "p1", acquired="host/alice", changed=200.0)
    assert client.get_place("p1").acquired_at == 200.0


def test_place_first_seen_held_uses_changed():
    client = _make_client()
    _push(client, "p1", acquired="host/alice", changed=150.0)
    assert client.get_place("p1").acquired_at == 150.0


def test_edit_while_held_keeps_the_clock():
    client = _make_client()
    _push(client, "p1", acquired="host/alice", changed=200.0)
    _push(client, "p1", acquired="host/alice", changed=900.0, comment="edited")
    assert client.get_place("p1").acquired_at == 200.0


def test_release_clears_and_reacquire_restarts():
    client = _make_client()
    _push(client, "p1", acquired="host/alice", changed=200.0)
    _push(client, "p1", acquired=None, changed=300.0)
    assert client.get_place("p1").acquired_at is None
    _push(client, "p1", acquired="host/alice", changed=400.0)
    assert client.get_place("p1").acquired_at == 400.0


def test_new_holder_restarts_the_clock():
    client = _make_client()
    _push(client, "p1", acquired="host/alice", changed=200.0)
    _push(client, "p1", acquired="host/bob", changed=500.0)
    assert client.get_place("p1").acquired_at == 500.0


def test_delete_forgets_the_hold():
    client = _make_client()
    _push(client, "p1", acquired="host/alice", changed=200.0)
    client._on_place_deleted("p1")
    _push(client, "p1", acquired=None, changed=300.0)
    assert client.get_place("p1").acquired_at is None


def test_websocket_update_carries_acquired_at():
    client = _make_client()
    seen = []
    client.on_update = seen.append
    _push(client, "p1", acquired="host/alice", changed=200.0)
    assert seen[-1]["type"] == "place_update"
    assert seen[-1]["data"]["acquired_at"] == 200.0
