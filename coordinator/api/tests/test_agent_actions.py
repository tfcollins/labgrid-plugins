"""Every agent action checks its own precondition in code before it changes anything."""

from __future__ import annotations

import asyncio
import os
import time

import aiosqlite
import pytest
import pytest_asyncio

from app.agent.actions import (
    ACTIONS,
    ActionError,
    ActionRefused,
    ActionUnavailable,
    check_action,
    prepare_action,
    run_action,
)
from app.agent.context import AgentContext
from app.agent.store import AgentStore
from app.board_health.store import BoardHealthStore
from app.models import PlaceModel, ReservationModel, ResourceMatchModel, ResourceModel
from app.places.hold_limits import PlaceHoldLimitStore
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder

API_NAME = "web-dashboard"
API_HOLDER = f"host/{API_NAME}"
DAY = 86400.0


class FakeClient:
    """Coordinator stand-in with labgrid's semantics for the calls actions make."""

    def __init__(self):
        self.connected = True
        self.places: dict[str, PlaceModel] = {}
        # An unrelated exporter is connected: the lab is not empty.
        self.resources: list[ResourceModel] = [
            ResourceModel(exporter="other", group="x", cls="NetworkService", name="ns", avail=True)
        ]
        self.reservations: list[ReservationModel] = []
        self.released: list[tuple[str, str | None]] = []

    def get_places(self):
        return [p.model_copy(deep=True) for p in self.places.values()]

    def get_place(self, name):
        place = self.places.get(name)
        return place.model_copy(deep=True) if place else None

    def get_resources(self, exporter_filter=None, cls_filter=None, avail_filter=None):
        return list(self.resources)

    async def get_reservations(self):
        return list(self.reservations)

    async def release_place(self, name, fromuser=None):
        self.released.append((name, fromuser))
        place = self.places.get(name)
        if place is None or (fromuser and place.acquired != fromuser):
            return
        place.acquired = None
        place.acquired_at = None

    async def delete_place(self, name):
        self.places.pop(name, None)

    async def delete_place_match(self, name, pattern, rename=None):
        place = self.places[name]
        place.matches = [m for m in place.matches if _pattern(m) != pattern]

    async def set_place_tags(self, name, tags):
        place = self.places[name]
        for key, value in tags.items():
            if value == "":
                place.tags.pop(key, None)
            else:
                place.tags[key] = value

    async def cancel_reservation(self, token):
        self.reservations = [r for r in self.reservations if r.token != token]


def _pattern(m: ResourceMatchModel) -> str:
    parts = [m.exporter, m.group, m.cls]
    if m.name:
        parts.append(m.name)
    return "/".join(parts)


class FakeNetBox:
    def __init__(self, boards=None, configured=True, fail=False):
        self.is_configured = configured
        self.boards = boards or {}
        self.fail = fail

    async def get_board(self, name):
        if self.fail:
            raise RuntimeError("netbox is down")
        return self.boards.get(name)


@pytest_asyncio.fixture
async def ctx(tmp_path):
    db = str(tmp_path / "h.db")
    recorder = Recorder(db)
    await recorder.start()
    health = BoardHealthStore(db)
    await health.initialize()
    agent_store = AgentStore(db)
    await agent_store.initialize()
    context = AgentContext(
        client=FakeClient(),
        recorder=recorder,
        place_store=PlaceAcquisitionStore(db),
        hold_limits=PlaceHoldLimitStore(db, fallback_default_seconds=28800),
        health_store=health,
        agent_store=agent_store,
        netbox=None,
        api_name=API_NAME,
        recovery_upload_dir=str(tmp_path / "uploads"),
    )
    yield context
    await recorder.stop()


async def _old_record(ctx, place, user_id=1, age=3600.0):
    """An acquisition record that is not from an acquire still in flight."""
    await ctx.place_store.claim(place, user_id)
    async with aiosqlite.connect(ctx.place_store.db_path) as conn:
        await conn.execute(
            "UPDATE place_acquisitions SET acquired_at = ? WHERE place_name = ?",
            (time.time() - age, place),
        )
        await conn.commit()


def _match(exporter="exp1", group="g1"):
    return ResourceMatchModel(exporter=exporter, group=group, cls="*")


def _resource(exporter="exp1", group="g1", name="NetworkService"):
    return ResourceModel(
        exporter=exporter, group=group, cls="NetworkService", name=name, avail=True
    )


# --- Shared rules ---


@pytest.mark.asyncio
async def test_unknown_action_and_bad_arguments_are_errors(ctx):
    with pytest.raises(ActionError, match="unknown action"):
        await run_action(ctx, "format_disk", {}, actor="agent")
    with pytest.raises(ActionError, match="invalid arguments"):
        await run_action(ctx, "delete_place", {}, actor="agent")
    with pytest.raises(ActionError, match="invalid arguments"):
        await run_action(ctx, "delete_place", {"place": "p", "force": True}, actor="agent")


@pytest.mark.asyncio
async def test_nothing_runs_while_the_coordinator_is_disconnected(ctx):
    # A disconnected client has an empty cache: every place would look deleted.
    await ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    ctx.client.connected = False
    with pytest.raises(ActionRefused, match="not connected"):
        await run_action(ctx, "clear_hold_limit_override", {"place": "gone"}, actor="agent")
    assert await ctx.hold_limits.overrides() == {"gone": 3600}


@pytest.mark.asyncio
async def test_every_action_declares_a_risk_and_a_title():
    assert ACTIONS
    for action in ACTIONS.values():
        assert action.risk in ("safe", "approval")
        assert action.summary


@pytest.mark.asyncio
async def test_applied_action_is_written_to_the_event_log(ctx):
    await ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    await run_action(ctx, "clear_hold_limit_override", {"place": "gone"}, actor="ann")
    await ctx.recorder.stop()  # flushes the queue
    events, _ = await ctx.recorder.get_events(event_type="agent_action_applied")
    assert len(events) == 1
    assert events[0]["place_name"] == "gone"
    assert events[0]["user"] == "ann"
    assert "clear_hold_limit_override" in events[0]["details"]
    ctx.recorder._consumer_task = None


# --- delete_orphan_acquisition_row ---


@pytest.mark.asyncio
async def test_acquisition_row_of_a_deleted_place_is_removed(ctx):
    await _old_record(ctx, "gone")
    await run_action(ctx, "delete_orphan_acquisition_row", {"place": "gone"}, actor="agent")
    assert await ctx.place_store.get("gone") is None


@pytest.mark.asyncio
async def test_acquisition_row_is_removed_when_the_api_no_longer_holds_the_place(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob-laptop/bob", acquired_at=1.0)
    await _old_record(ctx, "p")
    await run_action(ctx, "delete_orphan_acquisition_row", {"place": "p"}, actor="agent")
    assert await ctx.place_store.get("p") is None


@pytest.mark.asyncio
async def test_acquisition_row_of_a_live_dashboard_hold_is_kept(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired=API_HOLDER, acquired_at=1.0)
    await _old_record(ctx, "p")
    with pytest.raises(ActionRefused, match="still holds"):
        await run_action(ctx, "delete_orphan_acquisition_row", {"place": "p"}, actor="agent")
    assert await ctx.place_store.get("p") is not None


@pytest.mark.asyncio
async def test_a_fresh_acquisition_row_is_kept_for_an_acquire_that_may_still_complete(ctx):
    # The API keeps the record of an acquire labgrid has not answered yet; if
    # labgrid completes it late, the record is what says whose hold it is.
    ctx.client.places["p"] = PlaceModel(name="p")
    await ctx.place_store.claim("p", 1)
    with pytest.raises(ActionRefused, match="may still be completing"):
        await run_action(ctx, "delete_orphan_acquisition_row", {"place": "p"}, actor="agent")
    assert await ctx.place_store.get("p") is not None


@pytest.mark.asyncio
async def test_a_disconnect_while_waiting_for_the_place_lock_stops_the_action(ctx):
    # The check passed while connected; by the time the lock is free the
    # cache is stale, and the record must not be judged against it.
    await _old_record(ctx, "p")
    lock = ctx.place_store.lock("p")
    await lock.acquire()
    task = asyncio.create_task(
        run_action(ctx, "delete_orphan_acquisition_row", {"place": "p"}, actor="agent")
    )
    await asyncio.sleep(0.05)
    ctx.client.connected = False
    lock.release()
    with pytest.raises(ActionUnavailable, match="not connected"):
        await task
    assert await ctx.place_store.get("p") is not None


@pytest.mark.asyncio
async def test_missing_acquisition_row_is_refused(ctx):
    with pytest.raises(ActionRefused, match="no acquisition record"):
        await run_action(ctx, "delete_orphan_acquisition_row", {"place": "p"}, actor="agent")


# --- clear_hold_limit_override ---


@pytest.mark.asyncio
async def test_hold_limit_of_a_deleted_place_is_cleared(ctx):
    await ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    await run_action(ctx, "clear_hold_limit_override", {"place": "gone"}, actor="agent")
    assert await ctx.hold_limits.overrides() == {}


@pytest.mark.asyncio
async def test_hold_limit_of_an_existing_place_is_kept(ctx):
    ctx.client.places["p"] = PlaceModel(name="p")
    await ctx.hold_limits.set_override("p", 3600, updated_by="ann")
    with pytest.raises(ActionRefused, match="still exists"):
        await run_action(ctx, "clear_hold_limit_override", {"place": "p"}, actor="agent")
    assert await ctx.hold_limits.overrides() == {"p": 3600}


@pytest.mark.asyncio
async def test_clearing_a_hold_limit_that_is_not_set_is_refused(ctx):
    with pytest.raises(ActionRefused, match="no hold limit"):
        await run_action(ctx, "clear_hold_limit_override", {"place": "gone"}, actor="agent")


# --- release_orphaned_api_hold ---


@pytest.mark.asyncio
async def test_api_hold_without_a_record_is_released(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired=API_HOLDER, acquired_at=1.0)
    await run_action(ctx, "release_orphaned_api_hold", {"place": "p"}, actor="agent")
    assert ctx.client.places["p"].acquired is None


@pytest.mark.asyncio
async def test_api_hold_with_a_record_belongs_to_a_user_and_is_kept(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired=API_HOLDER, acquired_at=1.0)
    await ctx.place_store.claim("p", 1)
    with pytest.raises(ActionRefused, match="dashboard user"):
        await run_action(ctx, "release_orphaned_api_hold", {"place": "p"}, actor="agent")
    assert ctx.client.places["p"].acquired == API_HOLDER


@pytest.mark.asyncio
async def test_hold_by_someone_else_is_not_an_orphaned_api_hold(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob-laptop/bob", acquired_at=1.0)
    ctx.client.places["free"] = PlaceModel(name="free")
    for name in ("p", "free", "missing"):
        with pytest.raises(ActionRefused):
            await run_action(ctx, "release_orphaned_api_hold", {"place": name}, actor="agent")
    assert ctx.client.places["p"].acquired == "bob-laptop/bob"


# --- pruning ---


@pytest.mark.asyncio
async def test_event_pruning_is_off_by_default(ctx):
    with pytest.raises(ActionRefused, match="retention"):
        await run_action(ctx, "prune_events", {}, actor="agent")


@pytest.mark.asyncio
async def test_event_pruning_deletes_only_events_past_retention(ctx):
    ctx.event_retention_days = 30
    now = time.time()
    async with aiosqlite.connect(ctx.recorder.db_path) as conn:
        await conn.executemany(
            "INSERT INTO events (timestamp, event_type) VALUES (?, ?)",
            [(now - 40 * DAY, "old"), (now - 5 * DAY, "recent")],
        )
        await conn.commit()
    result = await run_action(ctx, "prune_events", {}, actor="agent")
    assert "1" in result
    events, _ = await ctx.recorder.get_events()
    # The prune itself is logged too, whenever the recorder's queue gets to it.
    kinds = [e["event_type"] for e in events if e["event_type"] != "agent_action_applied"]
    assert kinds == ["recent"]


@pytest.mark.asyncio
async def test_health_run_pruning_keeps_the_latest_run_of_each_place(ctx):
    ctx.health_run_retention_days = 30
    store = ctx.health_store
    old1 = await store.create_run(place_name="a", trigger="manual", triggered_by="x")
    old2 = await store.create_run(place_name="a", trigger="manual", triggered_by="x")
    only = await store.create_run(place_name="b", trigger="manual", triggered_by="x")
    fresh = await store.create_run(place_name="a", trigger="manual", triggered_by="x")
    async with aiosqlite.connect(store.db_path) as conn:
        await conn.execute(
            "UPDATE board_health_runs SET started_at = ?, status = 'passed' WHERE id IN (?, ?, ?)",
            (time.time() - 40 * DAY, old1.id, old2.id, only.id),
        )
        await conn.execute(
            "UPDATE board_health_runs SET status = 'passed' WHERE id = ?", (fresh.id,)
        )
        await conn.commit()

    await run_action(ctx, "prune_health_runs", {}, actor="agent")
    assert await store.get_run(old1.id) is None
    assert await store.get_run(old2.id) is None
    # b's only run is old, but it is what the Board Status tab shows for b.
    assert await store.get_run(only.id) is not None
    assert await store.get_run(fresh.id) is not None


@pytest.mark.asyncio
async def test_health_run_pruning_is_off_by_default(ctx):
    with pytest.raises(ActionRefused, match="retention"):
        await run_action(ctx, "prune_health_runs", {}, actor="agent")


@pytest.mark.asyncio
async def test_agent_run_pruning_uses_its_retention(ctx):
    ctx.agent_run_retention_days = 30
    run = await ctx.agent_store.create_run("cleanup", trigger="manual", triggered_by="x")
    await ctx.agent_store.finish_run(run.id, status="succeeded")
    keep = await ctx.agent_store.create_run("cleanup", trigger="manual", triggered_by="x")
    await ctx.agent_store.finish_run(keep.id, status="succeeded")
    async with aiosqlite.connect(ctx.agent_store.db_path) as conn:
        await conn.execute(
            "UPDATE agent_runs SET created_at = ? WHERE id = ?", (time.time() - 40 * DAY, run.id)
        )
        await conn.commit()
    await run_action(ctx, "prune_agent_runs", {}, actor="agent")
    assert await ctx.agent_store.get_run(run.id) is None
    assert await ctx.agent_store.get_run(keep.id) is not None


@pytest.mark.asyncio
async def test_only_recovery_uploads_older_than_a_day_are_removed(ctx, tmp_path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    old = uploads / "aaaa.img"
    new = uploads / "bbbb.img"
    other = uploads / "notes.txt"
    for f in (old, new, other):
        f.write_bytes(b"x" * 10)
    stale = time.time() - 2 * DAY
    os.utime(old, (stale, stale))
    os.utime(other, (stale, stale))

    result = await run_action(ctx, "remove_stale_recovery_uploads", {}, actor="agent")
    assert "1 file" in result
    assert not old.exists()
    assert new.exists()
    assert other.exists()  # not something the upload endpoint wrote


@pytest.mark.asyncio
async def test_housekeeping_with_nothing_to_do_changes_and_logs_nothing(ctx):
    ctx.event_retention_days = ctx.health_run_retention_days = 30
    for name in (
        "remove_stale_recovery_uploads",  # the upload directory does not even exist
        "prune_events",
        "prune_health_runs",
        "prune_agent_runs",
    ):
        with pytest.raises(ActionRefused, match="nothing to do"):
            await run_action(ctx, name, {}, actor="agent")
    await ctx.recorder.stop()
    ctx.recorder._consumer_task = None
    assert (await ctx.recorder.get_events())[1] == 0


# --- remove_place_from_health_schedule ---


async def _schedule(ctx, places):
    return await ctx.health_store.create_schedule(
        name="nightly",
        description=None,
        cron_expression="0 2 * * *",
        places=places,
        image=None,
        power_down=True,
    )


@pytest.mark.asyncio
async def test_deleted_place_is_taken_out_of_a_health_schedule(ctx):
    ctx.client.places["keep"] = PlaceModel(name="keep")
    s = await _schedule(ctx, ["keep", "gone"])
    args = {"schedule_id": s.id, "place": "gone"}
    await run_action(ctx, "remove_place_from_health_schedule", args, actor="ann")
    after = await ctx.health_store.get_schedule(s.id)
    assert after.places == ["keep"]
    assert after.enabled


@pytest.mark.asyncio
async def test_schedule_left_with_no_place_is_disabled_not_widened(ctx):
    s = await _schedule(ctx, ["gone"])
    args = {"schedule_id": s.id, "place": "gone"}
    result = await run_action(ctx, "remove_place_from_health_schedule", args, actor="ann")
    after = await ctx.health_store.get_schedule(s.id)
    # An empty list must never turn into "every place".
    assert after.places == ["gone"]
    assert not after.enabled
    assert "disabled" in result


@pytest.mark.asyncio
async def test_existing_place_stays_in_its_health_schedule(ctx):
    ctx.client.places["p"] = PlaceModel(name="p")
    s = await _schedule(ctx, ["p"])
    with pytest.raises(ActionRefused, match="still exists"):
        await run_action(
            ctx, "remove_place_from_health_schedule", {"schedule_id": s.id, "place": "p"}, actor="a"
        )
    with pytest.raises(ActionRefused, match="does not list"):
        await run_action(
            ctx, "remove_place_from_health_schedule", {"schedule_id": s.id, "place": "x"}, actor="a"
        )
    with pytest.raises(ActionRefused, match="no health schedule"):
        await run_action(
            ctx, "remove_place_from_health_schedule", {"schedule_id": 999, "place": "x"}, actor="a"
        )


# --- delete_place_match ---


@pytest.mark.asyncio
async def test_match_that_hits_nothing_is_deleted(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match("dead"), _match("exp1")])
    ctx.client.resources = [_resource("exp1")]
    args = {"place": "p", "pattern": "dead/g1/*"}
    await run_action(ctx, "delete_place_match", args, actor="ann")
    assert [m.exporter for m in ctx.client.places["p"].matches] == ["exp1"]


@pytest.mark.asyncio
async def test_match_that_hits_a_resource_is_kept(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match("exp1")])
    ctx.client.resources = [_resource("exp1")]
    with pytest.raises(ActionRefused, match="matches 1 resource"):
        await run_action(
            ctx, "delete_place_match", {"place": "p", "pattern": "exp1/g1/*"}, actor="ann"
        )
    assert len(ctx.client.places["p"].matches) == 1


@pytest.mark.asyncio
async def test_match_must_be_one_the_place_has(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match("exp1")])
    with pytest.raises(ActionRefused, match="has no match"):
        await run_action(ctx, "delete_place_match", {"place": "p", "pattern": "x/y/*"}, actor="a")
    with pytest.raises(ActionRefused, match="does not exist"):
        await run_action(ctx, "delete_place_match", {"place": "q", "pattern": "x/y/*"}, actor="a")


@pytest.mark.asyncio
async def test_netbox_managed_board_is_not_changed_from_here(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match("dead")], tags={"a": "1"})
    ctx.netbox = FakeNetBox(boards={"p": {"managed": True}})
    for action, args in (
        ("delete_place_match", {"place": "p", "pattern": "dead/g1/*"}),
        ("set_place_tags", {"place": "p", "set": {"b": "2"}}),
        ("delete_place", {"place": "p"}),
    ):
        with pytest.raises(ActionRefused, match="managed from NetBox"):
            await run_action(ctx, action, args, actor="ann")
    assert ctx.client.places["p"].tags == {"a": "1"}
    assert len(ctx.client.places["p"].matches) == 1


@pytest.mark.asyncio
async def test_unknown_managed_state_refuses_the_change(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match("dead")])
    ctx.netbox = FakeNetBox(fail=True)
    with pytest.raises(ActionRefused, match="cannot tell"):
        await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    assert "p" in ctx.client.places


@pytest.mark.asyncio
async def test_unmanaged_board_and_unconfigured_netbox_allow_the_change(ctx):
    ctx.client.places["p"] = PlaceModel(name="p")
    ctx.client.places["q"] = PlaceModel(name="q")
    ctx.netbox = FakeNetBox(boards={"p": {"managed": False}})
    await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    ctx.netbox = FakeNetBox(configured=False, fail=True)
    await run_action(ctx, "delete_place", {"place": "q"}, actor="ann")
    assert ctx.client.places == {}


# --- set_place_tags ---


@pytest.mark.asyncio
async def test_tags_are_set_and_removed(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", tags={"old": "1", "keep": "k"})
    args = {"place": "p", "set": {"boot-strategy": "BootFPGASoC"}, "remove": ["old"]}
    await run_action(ctx, "set_place_tags", args, actor="ann")
    assert ctx.client.places["p"].tags == {"keep": "k", "boot-strategy": "BootFPGASoC"}


@pytest.mark.asyncio
async def test_tag_change_that_changes_nothing_is_refused(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", tags={"a": "1"})
    with pytest.raises(ActionRefused, match="already"):
        await run_action(
            ctx, "set_place_tags", {"place": "p", "set": {"a": "1"}, "remove": ["zz"]}, actor="ann"
        )
    with pytest.raises(ActionRefused, match="does not exist"):
        await run_action(ctx, "set_place_tags", {"place": "q", "set": {"a": "1"}}, actor="ann")


@pytest.mark.asyncio
async def test_empty_tag_value_is_rejected(ctx):
    # labgrid treats an empty value as "delete"; removal has its own field.
    ctx.client.places["p"] = PlaceModel(name="p", tags={"a": "1"})
    with pytest.raises(ActionError, match="invalid arguments"):
        await run_action(ctx, "set_place_tags", {"place": "p", "set": {"a": ""}}, actor="ann")


# --- cancel_reservation ---


def _reservation(state="waiting"):
    return ReservationModel(owner="ci/runner", token="TOK", state=state)


@pytest.mark.asyncio
async def test_reservation_in_the_proposed_state_is_cancelled(ctx):
    ctx.client.reservations = [_reservation("waiting")]
    await run_action(ctx, "cancel_reservation", {"token": "TOK", "state": "waiting"}, actor="ann")
    assert ctx.client.reservations == []


@pytest.mark.asyncio
async def test_reservation_that_moved_on_is_left_alone(ctx):
    ctx.client.reservations = [_reservation("acquired")]
    with pytest.raises(ActionRefused, match="now 'acquired'"):
        await run_action(
            ctx, "cancel_reservation", {"token": "TOK", "state": "waiting"}, actor="ann"
        )
    with pytest.raises(ActionRefused, match="no longer exists"):
        await run_action(
            ctx, "cancel_reservation", {"token": "NOPE", "state": "waiting"}, actor="a"
        )
    assert len(ctx.client.reservations) == 1


# --- release_place ---


@pytest.mark.asyncio
async def test_the_hold_that_was_proposed_is_released(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob-laptop/bob", acquired_at=5000.25)
    args = {"place": "p", "holder": "bob-laptop/bob", "acquired_at": 5000.25}
    await run_action(ctx, "release_place", args, actor="ann")
    assert ctx.client.places["p"].acquired is None


@pytest.mark.asyncio
async def test_a_new_hold_on_the_same_place_is_not_released(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob-laptop/bob", acquired_at=9000.0)
    # Released and acquired again by the same person since the proposal.
    with pytest.raises(ActionRefused, match="different hold"):
        await run_action(
            ctx,
            "release_place",
            {"place": "p", "holder": "bob-laptop/bob", "acquired_at": 5000.0},
            actor="ann",
        )
    with pytest.raises(ActionRefused, match="different hold"):
        await run_action(
            ctx,
            "release_place",
            {"place": "p", "holder": "ci/runner", "acquired_at": 9000.0},
            actor="ann",
        )
    assert ctx.client.places["p"].acquired == "bob-laptop/bob"


# --- delete_place ---


@pytest.mark.asyncio
async def test_unused_place_is_deleted_with_its_hold_limit(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match("dead")])
    await ctx.hold_limits.set_override("p", 3600, updated_by="ann")
    await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    assert "p" not in ctx.client.places
    assert await ctx.hold_limits.overrides() == {}


@pytest.mark.asyncio
async def test_place_in_use_or_with_resources_is_not_deleted(ctx):
    ctx.client.places["held"] = PlaceModel(name="held", acquired="bob/bob", acquired_at=1.0)
    ctx.client.places["live"] = PlaceModel(name="live", matches=[_match("exp1")])
    ctx.client.resources = [_resource("exp1")]
    with pytest.raises(ActionRefused, match="acquired"):
        await run_action(ctx, "delete_place", {"place": "held"}, actor="ann")
    with pytest.raises(ActionRefused, match="resource"):
        await run_action(ctx, "delete_place", {"place": "live"}, actor="ann")
    with pytest.raises(ActionRefused, match="does not exist"):
        await run_action(ctx, "delete_place", {"place": "nope"}, actor="ann")
    assert set(ctx.client.places) == {"held", "live"}


# --- check without applying ---


@pytest.mark.asyncio
async def test_check_reports_without_changing_anything(ctx):
    ctx.client.places["p"] = PlaceModel(name="p")
    title = await check_action(ctx, "delete_place", {"place": "p"})
    assert "p" in title
    assert "p" in ctx.client.places
    with pytest.raises(ActionRefused):
        await check_action(ctx, "delete_place", {"place": "nope"})


# --- Nothing changes between the last check and the request ---


class RacingNetBox(FakeNetBox):
    """The lab changes during the NetBox lookup that precedes the request.

    An action asks NetBox twice: when it is checked, and again when it is
    applied. The change happens during the second, the last await before the
    coordinator is asked to change something.
    """

    def __init__(self, meanwhile):
        super().__init__()
        self.meanwhile = meanwhile
        self.lookups = 0

    async def get_board(self, name):
        self.lookups += 1
        await asyncio.sleep(0)
        if self.lookups == 2:
            self.meanwhile()
        return None


@pytest.mark.asyncio
async def test_a_place_acquired_during_the_netbox_lookup_is_not_deleted(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match()])

    def ci_acquires():
        ctx.client.places["p"].acquired = "ci/runner"

    ctx.netbox = RacingNetBox(ci_acquires)
    with pytest.raises(ActionRefused, match="acquired by ci/runner"):
        await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    assert "p" in ctx.client.places


@pytest.mark.asyncio
async def test_a_match_that_starts_matching_during_the_netbox_lookup_is_kept(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match()])
    ctx.netbox = RacingNetBox(lambda: ctx.client.resources.append(_resource()))
    with pytest.raises(ActionRefused, match="currently matches 1 resource"):
        await run_action(
            ctx, "delete_place_match", {"place": "p", "pattern": "exp1/g1/*"}, actor="ann"
        )
    assert len(ctx.client.places["p"].matches) == 1


@pytest.mark.asyncio
async def test_a_place_deleted_during_the_netbox_lookup_is_a_refusal_not_a_crash(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match()])
    ctx.netbox = RacingNetBox(lambda: ctx.client.places.pop("p", None))
    with pytest.raises(ActionRefused, match="does not exist"):
        await run_action(ctx, "set_place_tags", {"place": "p", "set": {"a": "b"}}, actor="ann")
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match()])
    ctx.netbox = RacingNetBox(lambda: ctx.client.places.pop("p", None))
    with pytest.raises(ActionRefused, match="does not exist"):
        await run_action(
            ctx, "delete_place_match", {"place": "p", "pattern": "exp1/g1/*"}, actor="ann"
        )


@pytest.mark.asyncio
async def test_a_match_of_an_acquired_place_is_not_deleted(ctx):
    ctx.client.places["p"] = PlaceModel(
        name="p", matches=[_match()], acquired="ci/runner", acquired_at=1.0
    )
    with pytest.raises(ActionRefused, match="acquired by ci/runner"):
        await run_action(
            ctx, "delete_place_match", {"place": "p", "pattern": "exp1/g1/*"}, actor="ann"
        )
    assert len(ctx.client.places["p"].matches) == 1


@pytest.mark.asyncio
async def test_every_place_wildcard_is_not_a_deleted_place_of_a_schedule(ctx):
    schedule = await _schedule(ctx, ["*"])
    with pytest.raises(ActionRefused, match="every place"):
        await run_action(
            ctx,
            "remove_place_from_health_schedule",
            {"schedule_id": schedule.id, "place": "*"},
            actor="ann",
        )
    after = await ctx.health_store.get_schedule(schedule.id)
    assert after.enabled and after.places == ["*"]


@pytest.mark.asyncio
async def test_a_release_names_the_exact_hold(ctx):
    # A rounded acquire time could be a later hold by the same holder.
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob/bob", acquired_at=5000.25)
    for rounded in (5000.3, 5000, 5001.0):
        with pytest.raises(ActionRefused, match="different hold"):
            await check_action(
                ctx, "release_place", {"place": "p", "holder": "bob/bob", "acquired_at": rounded}
            )


@pytest.mark.asyncio
async def test_not_being_able_to_check_is_told_apart_from_a_changed_situation(ctx):
    # A changed situation closes a proposal; a NetBox or coordinator outage must not.
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match()])
    ctx.netbox = FakeNetBox(fail=True)
    with pytest.raises(ActionUnavailable, match="cannot tell whether NetBox manages"):
        await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    ctx.netbox = None
    ctx.client.connected = False
    with pytest.raises(ActionUnavailable, match="not connected"):
        await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    assert "p" in ctx.client.places


# --- Second review round ---


@pytest.mark.asyncio
async def test_a_release_is_stored_with_the_holds_own_acquire_time(ctx):
    # A model that drops digits of the time must not produce a "new" fix.
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob/bob", acquired_at=1767225600.123456)
    stored = set()
    for typed in (1767225600.123456, 1767225600.1234, 1767225600.123):
        _title, args = await prepare_action(
            ctx, "release_place", {"place": "p", "holder": "bob/bob", "acquired_at": typed}
        )
        stored.add(args["acquired_at"])
    assert stored == {1767225600.123456}


@pytest.mark.asyncio
async def test_a_tag_fix_is_stored_as_the_change_it_makes(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", tags={"keep": "1", "old": "x", "older": "y"})
    plain = await prepare_action(
        ctx, "set_place_tags", {"place": "p", "set": {"carrier": "zcu102"}, "remove": ["old"]}
    )
    padded = await prepare_action(
        ctx,
        "set_place_tags",
        {
            "place": "p",
            "set": {"keep": "1", "carrier": "zcu102"},
            "remove": ["not-a-tag", "old"],
        },
    )
    assert plain == padded
    assert plain[1] == {"place": "p", "set": {"carrier": "zcu102"}, "remove": ["old"]}
    _t, a = await prepare_action(ctx, "set_place_tags", {"place": "p", "remove": ["older", "old"]})
    _t, b = await prepare_action(ctx, "set_place_tags", {"place": "p", "remove": ["old", "older"]})
    assert a == b


@pytest.mark.asyncio
async def test_a_disconnect_while_a_release_waits_for_the_place_lock_sends_nothing(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob/bob", acquired_at=5000.25)
    args = {"place": "p", "holder": "bob/bob", "acquired_at": 5000.25}
    lock = ctx.place_store.lock("p")
    await lock.acquire()
    task = asyncio.create_task(run_action(ctx, "release_place", args, actor="ann"))
    await asyncio.sleep(0.05)
    ctx.client.connected = False  # the cache is now stale: the hold may have changed
    lock.release()
    with pytest.raises(ActionUnavailable, match="not connected"):
        await task
    assert ctx.client.released == []
    assert ctx.client.places["p"].acquired == "bob/bob"


@pytest.mark.asyncio
async def test_a_coordinator_that_never_answers_does_not_hold_an_action_for_ever(ctx, monkeypatch):
    monkeypatch.setattr("app.agent.actions.APPLY_TIMEOUT", 0.05)
    ctx.client.places["p"] = PlaceModel(name="p")

    async def hang(name):
        await asyncio.sleep(30)

    ctx.client.delete_place = hang
    with pytest.raises(RuntimeError, match="may or may not have been applied"):
        await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")


@pytest.mark.asyncio
async def test_a_coordinator_error_while_checking_is_cannot_check_not_a_crash(ctx):
    async def broken():
        raise RuntimeError("stream closed")

    ctx.client.get_reservations = broken
    with pytest.raises(ActionUnavailable, match="reservations"):
        await check_action(ctx, "cancel_reservation", {"token": "T", "state": "waiting"})


@pytest.mark.asyncio
async def test_a_place_allocated_to_a_reservation_is_left_alone(ctx):
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match()], reservation="TOKEN1")
    with pytest.raises(ActionRefused, match="reservation"):
        await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    with pytest.raises(ActionRefused, match="reservation"):
        await run_action(
            ctx, "delete_place_match", {"place": "p", "pattern": "exp1/g1/*"}, actor="ann"
        )
    assert len(ctx.client.places["p"].matches) == 1


@pytest.mark.asyncio
async def test_nothing_is_deleted_as_unused_while_no_exporter_is_connected(ctx):
    # Just after a coordinator restart every place matches nothing.
    ctx.client.resources = []
    ctx.client.places["p"] = PlaceModel(name="p", matches=[_match()])
    with pytest.raises(ActionUnavailable, match="no resources at all"):
        await run_action(ctx, "delete_place", {"place": "p"}, actor="ann")
    with pytest.raises(ActionUnavailable, match="no resources at all"):
        await run_action(
            ctx, "delete_place_match", {"place": "p", "pattern": "exp1/g1/*"}, actor="ann"
        )
    assert "p" in ctx.client.places


@pytest.mark.asyncio
async def test_a_release_labgrid_does_not_answer_is_reported_as_unknown(ctx, monkeypatch):
    monkeypatch.setattr("app.places.release.RELEASE_TIMEOUT", 0.05)
    ctx.client.places["p"] = PlaceModel(name="p", acquired="bob/bob", acquired_at=5000.25)

    async def hang(name, fromuser=None):
        await asyncio.sleep(30)

    ctx.client.release_place = hang
    with pytest.raises(RuntimeError, match="may or may not"):
        await run_action(
            ctx,
            "release_place",
            {"place": "p", "holder": "bob/bob", "acquired_at": 5000.25},
            actor="ann",
        )


@pytest.mark.asyncio
async def test_an_orphan_release_labgrid_does_not_answer_is_reported_as_unknown(ctx, monkeypatch):
    monkeypatch.setattr("app.places.release.RELEASE_TIMEOUT", 0.05)
    ctx.client.places["p"] = PlaceModel(name="p", acquired=API_HOLDER, acquired_at=10.0)

    async def hang(name, fromuser=None):
        await asyncio.sleep(30)

    ctx.client.release_place = hang
    with pytest.raises(RuntimeError, match="may or may not"):
        await run_action(ctx, "release_orphaned_api_hold", {"place": "p"}, actor="ann")
