"""Hold-limit settings endpoints and the audit trail of a manual force release."""

from __future__ import annotations


def test_read_needs_no_login_and_shows_the_config_default(authed_lifespan_client):
    c = authed_lifespan_client
    r = c.get("/api/place-timeouts")
    assert r.status_code == 200
    assert r.json() == {"default_seconds": 28800, "overrides": {}}


def test_non_admin_cannot_change_settings(authed_lifespan_client):
    c = authed_lifespan_client
    assert c.put("/api/place-timeouts/default", json={"seconds": 3600}).status_code == 401
    c.login("alice")
    assert c.put("/api/place-timeouts/default", json={"seconds": 3600}).status_code == 403
    r = c.put("/api/places/vcu118-lab1/timeout", json={"seconds": 3600})
    assert r.status_code == 403


def test_admin_sets_default_and_override_then_clears(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    assert c.put("/api/place-timeouts/default", json={"seconds": 14400}).status_code == 200
    assert c.put("/api/places/vcu118-lab1/timeout", json={"seconds": 0}).status_code == 200
    assert c.get("/api/place-timeouts").json() == {
        "default_seconds": 14400,
        "overrides": {"vcu118-lab1": 0},
    }
    assert c.put("/api/places/vcu118-lab1/timeout", json={"seconds": None}).status_code == 200
    assert c.get("/api/place-timeouts").json()["overrides"] == {}


def test_out_of_range_values_rejected(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    assert c.put("/api/place-timeouts/default", json={"seconds": 60}).status_code == 422
    assert c.put("/api/place-timeouts/default", json={"seconds": -5}).status_code == 422
    r = c.put("/api/places/vcu118-lab1/timeout", json={"seconds": 40 * 86400})
    assert r.status_code == 422


def test_override_on_unknown_place_is_404(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    assert c.put("/api/places/nope/timeout", json={"seconds": 3600}).status_code == 404


def test_deleting_a_place_drops_its_override(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    c.put("/api/places/vcu118-lab1/timeout", json={"seconds": 3600})
    assert c.delete("/api/places/vcu118-lab1").status_code == 204
    assert c.get("/api/place-timeouts").json()["overrides"] == {}


def test_acquired_at_is_served(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    assert c.get("/api/places/vcu118-lab1").json()["acquired_at"] is None
    c.post("/api/places/vcu118-lab1/acquire")
    assert c.get("/api/places/vcu118-lab1").json()["acquired_at"] > 0


def test_force_release_of_outside_holder_passes_fromuser_and_is_logged(authed_lifespan_client):
    c = authed_lifespan_client
    coordinator = c.app.state.coordinator
    calls = []
    original = coordinator.release_place

    async def spy(name, fromuser=None):
        calls.append((name, fromuser))
        await original(name, fromuser=fromuser)

    coordinator.release_place = spy

    # The fixture's recorder drains its queue on a loop that is not running
    # during the request, so look at what was handed to it.
    recorded = []

    async def record_event(event_type, **kw):
        recorded.append({"event_type": event_type, **kw})

    c.app.state.recorder.record_event = record_event

    c.login("rooty", role="admin")
    r = c.post("/api/places/rpi-lab1/release?force=true")
    assert r.status_code == 200
    assert calls == [("rpi-lab1", "alice")]
    assert recorded == [
        {
            "event_type": "place_force_released",
            "place_name": "rpi-lab1",
            "user": "rooty",
            "details": "was held by alice",
        }
    ]


def test_own_release_is_not_logged_as_forced(authed_lifespan_client):
    c = authed_lifespan_client
    recorded = []

    async def record_event(event_type, **kw):
        recorded.append(event_type)

    c.app.state.recorder.record_event = record_event
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert recorded == []
