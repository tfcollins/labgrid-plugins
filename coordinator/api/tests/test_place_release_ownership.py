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


def test_force_release_refused_when_another_dashboard_user_holds_it_now(authed_lifespan_client):
    """All dashboard holds share one holder name; the acquire time tells them apart."""
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    seen = c.get("/api/places/vcu118-lab1").json()
    # alice releases and bob acquires while the admin still looks at alice's hold.
    c.post("/api/places/vcu118-lab1/release")
    c.post("/api/auth/logout")
    c.login("bob")
    c.post("/api/places/vcu118-lab1/acquire")
    c.app.state.coordinator._places["vcu118-lab1"].acquired_at = seen["acquired_at"] + 30
    c.post("/api/auth/logout")
    c.login("rooty", role="admin")
    c.app.state.coordinator.release_calls.clear()

    stale = {
        "force": "true",
        "expected_holder": seen["acquired"],
        "expected_acquired_at": seen["acquired_at"],
    }
    assert seen["acquired"] == API_HOLDER
    r = c.post("/api/places/vcu118-lab1/release", params=stale)
    assert r.status_code == 409
    assert c.app.state.coordinator.release_calls == []
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "bob"

    now = c.get("/api/places/vcu118-lab1").json()
    fresh = {**stale, "expected_acquired_at": now["acquired_at"]}
    assert c.post("/api/places/vcu118-lab1/release", params=fresh).status_code == 200
    assert _holder(c, "vcu118-lab1") is None


def test_release_reports_a_place_that_changed_hands_at_the_last_moment(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("rooty", role="admin")
    coordinator = c.app.state.coordinator
    real = coordinator.get_place
    reads = []

    def get_place(name):
        place = real(name)
        reads.append(name)
        if len(reads) == 2 and place is not None:
            # Second read, by the release itself: a new job has the place.
            place.acquired = "ci-host/new-job"
        return place

    coordinator.get_place = get_place
    r = c.post("/api/places/rpi-lab1/release", params={"force": "true"})
    assert r.status_code == 409
    assert "changed hands" in r.json()["detail"]
    assert coordinator.release_calls == []


def test_release_that_times_out_says_so(authed_lifespan_client, monkeypatch):
    import asyncio

    from app.places import release

    monkeypatch.setattr(release, "RELEASE_TIMEOUT", 0.05)
    c = authed_lifespan_client
    c.login("rooty", role="admin")

    async def never(name, fromuser=None):
        await asyncio.sleep(3600)

    c.app.state.coordinator.release_place = never
    r = c.post("/api/places/rpi-lab1/release", params={"force": "true"})
    assert r.status_code == 502
    assert "did not answer" in r.json()["detail"]


# --- acquire -----------------------------------------------------------------


def test_acquiring_twice_keeps_the_place_releasable(authed_lifespan_client):
    """A double click must not leave the user locked out of their own place."""
    c = authed_lifespan_client
    c.login("alice")
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200
    # labgrid was asked once; a second request would have been refused.
    assert c.app.state.coordinator.acquire_calls == ["vcu118-lab1"]
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "alice"
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert _holder(c, "vcu118-lab1") is None


def test_acquire_refused_by_labgrid_leaves_no_ownership_record(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("bob")
    r = c.post("/api/places/rpi-lab1/acquire")  # held by "alice" outside the dashboard
    assert r.status_code == 502
    assert _holder(c, "rpi-lab1") == "alice"
    assert c.get("/api/places/rpi-lab1").json()["acquired_username"] is None
    # ...so it does not look like bob's place to the release route either.
    assert c.post("/api/places/rpi-lab1/release").status_code == 403


def _record(c, name):
    import asyncio

    return asyncio.run(c.app.state.place_acq_store.get(name))


def test_acquire_that_never_answers_fails_and_does_not_block_the_place(
    authed_lifespan_client, monkeypatch
):
    """The place's lock is held during the call; a hung call must let go of it."""
    import asyncio

    from app.routers import places

    monkeypatch.setattr(places, "ACQUIRE_TIMEOUT", 0.05)
    c = authed_lifespan_client
    c.login("alice")
    coordinator = c.app.state.coordinator
    real = coordinator.acquire_place
    state = {"cancelled": False}

    async def never(name):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    coordinator.acquire_place = never
    r = c.post("/api/places/vcu118-lab1/acquire")
    assert r.status_code == 502
    assert "no answer" in r.json()["detail"]
    # The request to labgrid is left to finish, not cancelled halfway.
    assert state["cancelled"] is False
    # alice's record waits for it, but nobody is shown as owner of a free place.
    assert _record(c, "vcu118-lab1") is not None
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] is None

    # The lock is free again and the waiting record does not block another user.
    coordinator.acquire_place = real
    c.post("/api/auth/logout")
    c.login("bob")
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "bob"
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert _record(c, "vcu118-lab1") is None


def test_acquire_that_completes_after_the_timeout_belongs_to_the_user(
    authed_lifespan_client, monkeypatch
):
    """Slow exporters: labgrid finishes the acquire after the request gave up."""
    import asyncio
    import time

    from app.routers import places

    monkeypatch.setattr(places, "ACQUIRE_TIMEOUT", 0.05)
    c = authed_lifespan_client
    c.login("alice")
    coordinator = c.app.state.coordinator
    real = coordinator.acquire_place
    gate = {"open": False}

    async def slow(name):
        while not gate["open"]:
            await asyncio.sleep(0.01)
        await real(name)

    coordinator.acquire_place = slow
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 502
    gate["open"] = True
    deadline = time.time() + 5
    while _holder(c, "vcu118-lab1") is None and time.time() < deadline:
        time.sleep(0.02)

    assert _holder(c, "vcu118-lab1") == API_HOLDER
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "alice"
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert _holder(c, "vcu118-lab1") is None


def _wait_until(condition, seconds=5.0):
    import time

    deadline = time.time() + seconds
    while not condition() and time.time() < deadline:
        time.sleep(0.02)
    return condition()


def test_acquire_that_fails_after_the_timeout_leaves_no_record(authed_lifespan_client, monkeypatch):
    """A CI job got the place first; the user must not keep a record for it."""
    import asyncio

    from app.routers import places

    monkeypatch.setattr(places, "ACQUIRE_TIMEOUT", 0.05)
    c = authed_lifespan_client
    c.login("alice")
    coordinator = c.app.state.coordinator
    gate = {"open": False}

    async def refused_late(name):
        while not gate["open"]:
            await asyncio.sleep(0.01)
        raise RuntimeError(f"Place {name} is already acquired")

    coordinator.acquire_place = refused_late
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 502
    assert _record(c, "vcu118-lab1") is not None
    coordinator._places["vcu118-lab1"].acquired = "ci-host/runner"
    gate["open"] = True

    assert _wait_until(lambda: _record(c, "vcu118-lab1") is None)
    assert _holder(c, "vcu118-lab1") == "ci-host/runner"
    assert coordinator.release_calls == []


def test_record_of_an_acquire_that_is_never_answered_is_given_up(
    authed_lifespan_client, monkeypatch
):
    import asyncio

    from app.routers import places

    monkeypatch.setattr(places, "ACQUIRE_TIMEOUT", 0.05)
    monkeypatch.setattr(places, "LATE_ACQUIRE_WAIT", 0.1)
    c = authed_lifespan_client
    c.login("alice")

    async def never(name):
        await asyncio.sleep(3600)

    c.app.state.coordinator.acquire_place = never
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 502
    assert _wait_until(lambda: _record(c, "vcu118-lab1") is None)
    assert _holder(c, "vcu118-lab1") is None


def test_follow_up_of_a_late_acquire_leaves_a_newer_record_alone(
    authed_lifespan_client, monkeypatch
):
    """bob acquired while alice's timed-out request was still pending."""
    import asyncio

    from app.routers import places

    monkeypatch.setattr(places, "ACQUIRE_TIMEOUT", 0.05)
    c = authed_lifespan_client
    c.login("alice")
    coordinator = c.app.state.coordinator
    real = coordinator.acquire_place
    gate = {"open": False}
    settled = {"done": False}

    async def refused_late(name):
        while not gate["open"]:
            await asyncio.sleep(0.01)
        settled["done"] = True
        raise RuntimeError(f"Place {name} is already acquired")

    coordinator.acquire_place = refused_late
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 502
    coordinator.acquire_place = real
    c.post("/api/auth/logout")
    c.login("bob")
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200

    gate["open"] = True
    assert _wait_until(lambda: settled["done"])
    assert not _wait_until(lambda: _record(c, "vcu118-lab1") is None, seconds=0.3)
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "bob"
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200


def test_acquire_whose_answer_was_lost_keeps_its_owner(authed_lifespan_client):
    """labgrid acquired the place but the reply failed: the user still owns it."""
    c = authed_lifespan_client
    c.login("alice")
    coordinator = c.app.state.coordinator
    real = coordinator.acquire_place

    async def acquire_then_fail(name):
        await real(name)
        raise RuntimeError("stream closed")

    coordinator.acquire_place = acquire_then_fail
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "alice"
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert _holder(c, "vcu118-lab1") is None


def test_failed_acquire_while_disconnected_keeps_an_existing_record(authed_lifespan_client):
    """Without a view of the place nothing is known about the hold: delete nothing."""
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    coordinator = c.app.state.coordinator
    coordinator._connected = False

    async def unreachable(name):
        raise RuntimeError("coordinator unreachable")

    coordinator.acquire_place = unreachable
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 502
    coordinator._connected = True
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "alice"


def test_another_user_can_take_over_a_dashboard_hold_that_lost_its_record(authed_lifespan_client):
    import asyncio

    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    asyncio.run(c.app.state.place_acq_store.force_release("vcu118-lab1"))
    c.post("/api/auth/logout")
    c.login("bob")
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200
    assert c.app.state.coordinator.acquire_calls == ["vcu118-lab1"]
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "bob"
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200


def test_other_user_cannot_acquire_a_dashboard_hold(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    c.post("/api/auth/logout")
    c.login("bob")
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 409
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "alice"


def test_leftover_record_of_an_ended_hold_does_not_block_the_next_user(authed_lifespan_client):
    """labgrid released alice's hold but her record stayed behind."""
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    place = c.app.state.coordinator._places["vcu118-lab1"]
    place.acquired = None
    place.acquired_at = None
    c.post("/api/auth/logout")
    c.login("bob")
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200
    assert c.get("/api/places/vcu118-lab1").json()["acquired_username"] == "bob"
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200


def test_dashboard_hold_that_lost_its_record_can_be_taken_over(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    c.post("/api/places/vcu118-lab1/acquire")
    import asyncio

    asyncio.run(c.app.state.place_acq_store.force_release("vcu118-lab1"))
    assert c.post("/api/places/vcu118-lab1/release").status_code == 403
    assert c.post("/api/places/vcu118-lab1/acquire").status_code == 200
    assert c.post("/api/places/vcu118-lab1/release").status_code == 200
    assert _holder(c, "vcu118-lab1") is None


@pytest.mark.parametrize("value", ["8", "-1", "1799", str(31 * 86400)])
def test_configured_default_outside_the_accepted_range_is_rejected(monkeypatch, value):
    monkeypatch.setenv("LG_PLACE_MAX_HOLD_SECONDS", value)
    with pytest.raises(ValueError):
        Settings()


@pytest.mark.parametrize("value,expected", [("0", 0), ("1800", 1800), ("28800", 28800)])
def test_configured_default_in_range_is_accepted(monkeypatch, value, expected):
    monkeypatch.setenv("LG_PLACE_MAX_HOLD_SECONDS", value)
    assert Settings().place_max_hold_seconds == expected
