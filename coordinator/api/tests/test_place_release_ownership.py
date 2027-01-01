"""Who may release a place, and which hold a release applies to.

labgrid's ReleasePlace does not check the caller, so these rules live in the API.
"""

from __future__ import annotations

import pytest

from app.config import Settings
from tests.conftest import API_HOLDER

# In the fixture data "rpi-lab1" is held by "alice" from outside the dashboard
# (a labgrid-client or CI identity; no dashboard ownership record), and
# "vcu118-lab1" is free.


def _holder(c, name):
    return c.get(f"/api/places/{name}").json()["acquired"]


def test_user_cannot_release_a_place_held_outside_the_dashboard(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("bob")
    r = c.post("/api/places/rpi-lab1/release")
    assert r.status_code == 403
    assert _holder(c, "rpi-lab1") == "alice"
    assert c.app.state.coordinator.release_calls == []


def test_admin_plain_release_of_an_outside_hold_is_refused_too(authed_lifespan_client):
    """Admins have to say force; a plain release never frees someone else's hold."""
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    assert c.post("/api/places/rpi-lab1/release").status_code == 403
    assert _holder(c, "rpi-lab1") == "alice"


def test_releasing_a_free_place_is_a_conflict(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("bob")
    assert c.post("/api/places/vcu118-lab1/release").status_code == 409
    c.post("/api/auth/logout")
    c.login("rooty", role="admin")
    assert c.post("/api/places/vcu118-lab1/release?force=true").status_code == 409
    assert c.app.state.coordinator.release_calls == []


def test_release_of_unknown_place_is_404(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("bob")
    assert c.post("/api/places/nope/release").status_code == 404


def test_owner_release_names_the_dashboard_hold(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert c.app.state.coordinator.release_calls == [("vcu118-lab1", API_HOLDER)]
    assert _holder(c, "vcu118-lab1") is None


def test_owner_with_a_stale_record_does_not_release_the_new_holder(authed_lifespan_client):
    """The dashboard's lock was lost and a CI job holds the place now."""
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    place = c.app.state.coordinator._places["vcu118-lab1"]
    place.acquired = "ci-host/runner"
    # The dashboard does not claim a place it no longer holds.
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] is None

    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert _holder(c, "vcu118-lab1") == "ci-host/runner"
    assert c.app.state.coordinator.release_calls == []
    # The stale record is gone: alice no longer appears as the owner.
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] is None


def test_force_release_with_the_expected_holder(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    r = c.post("/api/places/rpi-lab1/release", params={"force": "true", "expected_holder": "alice"})
    assert r.status_code == 200
    assert c.app.state.coordinator.release_calls == [("rpi-lab1", "alice")]
    assert _holder(c, "rpi-lab1") is None


def test_force_release_refused_when_the_holder_is_not_the_one_confirmed(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    r = c.post(
        "/api/places/rpi-lab1/release", params={"force": "true", "expected_holder": "ci-host/old"}
    )
    assert r.status_code == 409
    assert "alice" in r.json()["detail"]
    assert _holder(c, "rpi-lab1") == "alice"
    assert c.app.state.coordinator.release_calls == []


def test_failed_labgrid_release_keeps_the_ownership_record(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")

    async def boom(name, fromuser=None):
        raise RuntimeError("coordinator unreachable")

    c.app.state.coordinator.release_place = boom
    r = c.post("/api/places/vcu118-lab1/release")
    assert r.status_code == 502
    assert "DB record cleared" not in r.json()["detail"]
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "alice"


@pytest.mark.parametrize("value", ["8", "-1", "1799", str(31 * 86400)])
def test_configured_default_outside_the_accepted_range_is_rejected(monkeypatch, value):
    monkeypatch.setenv("LG_PLACE_MAX_HOLD_SECONDS", value)
    with pytest.raises(ValueError):
        Settings()


@pytest.mark.parametrize("value,expected", [("0", 0), ("1800", 1800), ("28800", 28800)])
def test_configured_default_in_range_is_accepted(monkeypatch, value, expected):
    monkeypatch.setenv("LG_PLACE_MAX_HOLD_SECONDS", value)
    assert Settings().place_max_hold_seconds == expected
