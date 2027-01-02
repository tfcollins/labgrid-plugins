"""The fixed set of changes the agent can make.

The model never changes anything itself: it can only name one of these actions
with arguments. Each action checks in code that the situation it is meant for
really holds, at the moment it runs, and refuses otherwise. ``safe`` actions
may run unattended in the cleanup task; ``approval`` actions wait for an admin.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, StringConstraints, ValidationError

from ..places.release import ReleaseNotAnswered, is_api_identity, release_hold_locked
from .context import AgentContext, match_pattern, matched_resources

logger = logging.getLogger(__name__)

DAY = 86400.0
# Longer than any acquire through the API can stay unanswered.
FRESH_RECORD_SECONDS = 900.0
# No coordinator request of an action may hold an approval for longer than this.
APPLY_TIMEOUT = 60.0
# A recovery upload is deleted when its request ends and a recovery times out
# after 30 minutes, so a file this old was left behind by a crash.
STALE_UPLOAD_SECONDS = DAY

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ActionError(Exception):
    """The request itself is wrong: unknown action or malformed arguments."""


class ActionRefused(Exception):
    """The action's precondition does not hold (any more); nothing was changed."""


class ActionUnavailable(ActionRefused):
    """The precondition cannot be checked right now; nothing was changed.

    Unlike a plain refusal this says nothing about the lab: the same action
    may well apply once the coordinator or NetBox answers again.
    """


class ActionTimedOut(RuntimeError):
    """The coordinator did not answer; whether the change was made is unknown."""


class _Args(BaseModel):
    model_config = {"extra": "forbid"}


class NoArgs(_Args):
    pass


class PlaceArgs(_Args):
    place: Name


class ScheduleArgs(_Args):
    schedule_id: int
    place: Name


class MatchArgs(_Args):
    place: Name
    pattern: Name


class TagArgs(_Args):
    place: Name
    set: dict[Name, Name] = {}
    remove: list[Name] = []


class ReservationArgs(_Args):
    token: Name
    state: Name


class ReleaseArgs(_Args):
    place: Name
    holder: Name
    acquired_at: float


@dataclass(frozen=True)
class Action:
    name: str
    risk: str  # "safe" | "approval"
    summary: str  # one line for the model and the docs
    args_model: type[_Args]
    title: Callable[[Any], str]
    check: Callable[[AgentContext, Any], Awaitable[None]]
    apply: Callable[[AgentContext, Any], Awaitable[str]]
    # The arguments reduced to the change they make right now, so that two
    # spellings of one fix are stored, compared and ignored as one. Awaits nothing.
    canonical: Callable[[AgentContext, Any], Any] | None = None

    def schema(self) -> dict:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return schema


ACTIONS: dict[str, Action] = {}


def _register(action: Action) -> None:
    ACTIONS[action.name] = action


# --- Shared checks ---


def _require_connected(ctx: AgentContext) -> None:
    # A disconnected client has an empty or stale cache, in which every place
    # looks deleted and every hold looks gone.
    if not ctx.client.connected:
        raise ActionUnavailable("the coordinator is not connected; nothing can be verified")


def _live_place(ctx: AgentContext, name: str):
    """The place as the coordinator reports it now, or None.

    Every read an action bases a decision on goes through here, so a
    connection lost while the action was waiting (for a lock, for NetBox) is
    noticed instead of being read as "the place is gone".
    """
    _require_connected(ctx)
    return ctx.client.get_place(name)


def _live_resources(ctx: AgentContext) -> list:
    """Every resource the coordinator knows, for deciding that something matches nothing.

    Just after a coordinator restart no exporter has registered yet and every
    match of every place selects nothing. That says nothing about the matches.
    """
    _require_connected(ctx)
    resources = ctx.client.get_resources()
    if not resources:
        raise ActionUnavailable(
            "the coordinator reports no resources at all; exporters may still be "
            "reconnecting, so 'matches nothing' cannot be told apart from that"
        )
    return resources


def _refuse_if_reserved(place) -> None:
    if place.reservation:
        raise ActionRefused(
            f"'{place.name}' is allocated to reservation {place.reservation}; it is left alone"
        )


def _release_unknown(place: str, e: Exception) -> ActionTimedOut:
    return ActionTimedOut(
        f"{e}; '{place}' is still held, but the release may or may not still go through, "
        "check the lab"
    )


def _require_place(ctx: AgentContext, name: str):
    place = _live_place(ctx, name)
    if place is None:
        raise ActionRefused(f"place '{name}' does not exist")
    return place


def _require_absent(ctx: AgentContext, name: str) -> None:
    if _live_place(ctx, name) is not None:
        raise ActionRefused(f"place '{name}' still exists")


async def _refuse_if_managed(ctx: AgentContext, name: str) -> None:
    """Tags, matches and the place itself belong to NetBox for a managed board.

    The agent on the exporter host rewrites them every cycle, so a change made
    here would be undone.
    """
    netbox = ctx.netbox
    if netbox is None or not netbox.is_configured:
        return
    try:
        board = await netbox.get_board(name)
    except Exception as e:
        raise ActionUnavailable(
            f"cannot tell whether NetBox manages '{name}' ({type(e).__name__}); not changing it"
        ) from e
    if board and board.get("managed"):
        raise ActionRefused(f"'{name}' is managed from NetBox; change it there")


def _retention_cutoff(days: int, what: str) -> float:
    if days <= 0:
        raise ActionRefused(f"{what} retention is off (0 days); nothing is pruned")
    return time.time() - days * DAY


def _require_some(n: int, nothing: str) -> None:
    """Housekeeping that found nothing to do is not a change worth logging."""
    if n == 0:
        raise ActionRefused(f"nothing to do: {nothing}")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


# --- delete_orphan_acquisition_row ---


async def _check_orphan_row(ctx: AgentContext, args: PlaceArgs) -> None:
    record = await ctx.place_store.get(args.place)
    if record is None:
        raise ActionRefused(f"there is no acquisition record for '{args.place}'")
    if time.time() - record.acquired_at < FRESH_RECORD_SECONDS:
        # An acquire labgrid has not answered yet keeps its record, and the
        # record is what names the owner if the acquire completes late.
        raise ActionRefused(
            f"the acquisition record for '{args.place}' is recent; "
            "its acquire may still be completing"
        )
    place = _live_place(ctx, args.place)
    if place is not None and is_api_identity(place.acquired, ctx.api_name):
        raise ActionRefused(f"the dashboard still holds '{args.place}'; its record is in use")


async def _apply_orphan_row(ctx: AgentContext, args: PlaceArgs) -> str:
    # An acquire through the API writes its record under this lock before it
    # asks labgrid, so the check must be repeated inside it.
    async with ctx.place_store.lock(args.place):
        await _check_orphan_row(ctx, args)
        await ctx.place_store.force_release(args.place)
    return f"removed the leftover acquisition record for '{args.place}'"


_register(
    Action(
        name="delete_orphan_acquisition_row",
        risk="safe",
        summary="Remove the dashboard's acquisition record of a place that no longer exists "
        "or that the dashboard no longer holds.",
        args_model=PlaceArgs,
        title=lambda a: f"Remove the leftover acquisition record for '{a.place}'",
        check=_check_orphan_row,
        apply=_apply_orphan_row,
    )
)


# --- clear_hold_limit_override ---


async def _check_hold_limit(ctx: AgentContext, args: PlaceArgs) -> None:
    if args.place not in await ctx.hold_limits.overrides():
        raise ActionRefused(f"no hold limit is set for '{args.place}'")
    _require_absent(ctx, args.place)


async def _apply_hold_limit(ctx: AgentContext, args: PlaceArgs) -> str:
    await ctx.hold_limits.clear_override(args.place)
    return f"cleared the hold limit of the deleted place '{args.place}'"


_register(
    Action(
        name="clear_hold_limit_override",
        risk="safe",
        summary="Clear a per-place hold limit whose place no longer exists.",
        args_model=PlaceArgs,
        title=lambda a: f"Clear the hold limit of the deleted place '{a.place}'",
        check=_check_hold_limit,
        apply=_apply_hold_limit,
    )
)


# --- release_orphaned_api_hold ---


async def _orphan_holder(ctx: AgentContext, args: PlaceArgs) -> str:
    """The dashboard identity holding the place for nobody; refuses otherwise."""
    if await ctx.place_store.get(args.place) is not None:
        raise ActionRefused(f"'{args.place}' is held for a dashboard user; that hold is in use")
    # Read after the database, so nothing is awaited between this look at the
    # holder and the release request that names it.
    place = _require_place(ctx, args.place)
    if not is_api_identity(place.acquired, ctx.api_name):
        raise ActionRefused(f"'{args.place}' is not held by the dashboard")
    return place.acquired


async def _check_orphan_hold(ctx: AgentContext, args: PlaceArgs) -> None:
    await _orphan_holder(ctx, args)


async def _apply_orphan_hold(ctx: AgentContext, args: PlaceArgs) -> str:
    async with ctx.place_store.lock(args.place):
        holder = await _orphan_holder(ctx, args)
        try:
            released = await release_hold_locked(
                ctx.client, ctx.place_store, args.place, holder=holder
            )
        except ReleaseNotAnswered as e:
            raise _release_unknown(args.place, e) from e
        if not released:
            raise ActionRefused(f"the hold on '{args.place}' ended before it was released")
    return f"released '{args.place}', which the dashboard held for nobody"


_register(
    Action(
        name="release_orphaned_api_hold",
        risk="safe",
        summary="Release a place the dashboard holds although no dashboard user owns the hold "
        "(left behind by an earlier API instance).",
        args_model=PlaceArgs,
        title=lambda a: f"Release '{a.place}', held by the dashboard for nobody",
        check=_check_orphan_hold,
        apply=_apply_orphan_hold,
    )
)


# --- Pruning ---


async def _check_prune_events(ctx: AgentContext, _args: NoArgs) -> None:
    _retention_cutoff(ctx.event_retention_days, "Event Log")


async def _apply_prune_events(ctx: AgentContext, _args: NoArgs) -> str:
    cutoff = _retention_cutoff(ctx.event_retention_days, "Event Log")
    n = await ctx.recorder.prune_events(before=cutoff)
    _require_some(n, f"no events older than {ctx.event_retention_days} days")
    return f"deleted {_plural(n, 'event')} older than {ctx.event_retention_days} days"


_register(
    Action(
        name="prune_events",
        risk="safe",
        summary="Delete Event Log entries older than the configured retention.",
        args_model=NoArgs,
        title=lambda _a: "Delete Event Log entries past their retention",
        check=_check_prune_events,
        apply=_apply_prune_events,
    )
)


async def _check_prune_health(ctx: AgentContext, _args: NoArgs) -> None:
    _retention_cutoff(ctx.health_run_retention_days, "health run")


async def _apply_prune_health(ctx: AgentContext, _args: NoArgs) -> str:
    cutoff = _retention_cutoff(ctx.health_run_retention_days, "health run")
    n = await ctx.health_store.prune_runs(before=cutoff)
    _require_some(n, f"no board health runs older than {ctx.health_run_retention_days} days")
    return (
        f"deleted {_plural(n, 'board health run')} older than "
        f"{ctx.health_run_retention_days} days (the latest run of each place is kept)"
    )


_register(
    Action(
        name="prune_health_runs",
        risk="safe",
        summary="Delete board health runs older than the configured retention, keeping the "
        "latest run of each place.",
        args_model=NoArgs,
        title=lambda _a: "Delete board health runs past their retention",
        check=_check_prune_health,
        apply=_apply_prune_health,
    )
)


async def _check_prune_agent(ctx: AgentContext, _args: NoArgs) -> None:
    _retention_cutoff(ctx.agent_run_retention_days, "agent run")


async def _apply_prune_agent(ctx: AgentContext, _args: NoArgs) -> str:
    cutoff = _retention_cutoff(ctx.agent_run_retention_days, "agent run")
    n = await ctx.agent_store.prune_runs(before=cutoff)
    _require_some(n, f"no agent runs older than {ctx.agent_run_retention_days} days")
    return f"deleted {_plural(n, 'agent run')} older than {ctx.agent_run_retention_days} days"


_register(
    Action(
        name="prune_agent_runs",
        risk="safe",
        summary="Delete the agent's own finished runs and their logs older than the retention.",
        args_model=NoArgs,
        title=lambda _a: "Delete agent runs past their retention",
        check=_check_prune_agent,
        apply=_apply_prune_agent,
    )
)


def _stale_uploads(directory: str | None) -> list[Path]:
    if not directory:
        return []
    root = Path(directory)
    if not root.is_dir():
        return []
    cutoff = time.time() - STALE_UPLOAD_SECONDS
    stale = []
    for path in root.glob("*.img"):  # the only files the upload endpoint writes
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_mtime < cutoff:
                stale.append(path)
        except OSError:
            continue
    return sorted(stale)


async def _check_uploads(ctx: AgentContext, _args: NoArgs) -> None:
    _require_some(
        len(_stale_uploads(ctx.recovery_upload_dir)), "no recovery upload is older than a day"
    )


async def _apply_uploads(ctx: AgentContext, _args: NoArgs) -> str:
    removed, freed = 0, 0
    for path in _stale_uploads(ctx.recovery_upload_dir):
        try:
            size = path.stat().st_size
            os.remove(path)
        except OSError as e:
            logger.warning("could not remove stale recovery upload %s: %s", path, e)
            continue
        removed += 1
        freed += size
    return f"removed {_plural(removed, 'file')} ({freed} bytes) left behind by recovery uploads"


_register(
    Action(
        name="remove_stale_recovery_uploads",
        risk="safe",
        summary="Delete recovery image uploads older than a day that an interrupted recovery "
        "left on disk.",
        args_model=NoArgs,
        title=lambda _a: "Remove recovery uploads left behind for more than a day",
        check=_check_uploads,
        apply=_apply_uploads,
    )
)


# --- remove_place_from_health_schedule ---


async def _check_schedule(ctx: AgentContext, args: ScheduleArgs):
    schedule = await ctx.health_store.get_schedule(args.schedule_id)
    if schedule is None:
        raise ActionRefused(f"there is no health schedule {args.schedule_id}")
    if args.place == "*":
        raise ActionRefused("'*' in a health schedule means every place, not a deleted place")
    if args.place not in schedule.places:
        raise ActionRefused(f"health schedule '{schedule.name}' does not list '{args.place}'")
    _require_absent(ctx, args.place)
    return schedule


async def _apply_schedule(ctx: AgentContext, args: ScheduleArgs) -> str:
    schedule = await _check_schedule(ctx, args)
    remaining = [p for p in schedule.places if p != args.place]
    if not remaining:
        # An empty place list is read as "every place", so the schedule is
        # switched off instead of being emptied.
        await ctx.health_store.update_schedule(schedule.id, enabled=False)
        return (
            f"'{args.place}' was the only place of health schedule '{schedule.name}'; "
            "the schedule was disabled"
        )
    await ctx.health_store.update_schedule(schedule.id, places=remaining)
    return f"removed the deleted place '{args.place}' from health schedule '{schedule.name}'"


async def _check_schedule_only(ctx: AgentContext, args: ScheduleArgs) -> None:
    await _check_schedule(ctx, args)


_register(
    Action(
        name="remove_place_from_health_schedule",
        risk="approval",
        summary="Take a place that no longer exists out of a board health schedule (the "
        "schedule is disabled instead when it would be left with no place).",
        args_model=ScheduleArgs,
        title=lambda a: (
            f"Remove the deleted place '{a.place}' from health schedule {a.schedule_id}"
        ),
        check=_check_schedule_only,
        apply=_apply_schedule,
    )
)


# --- delete_place_match ---


def _dead_match(ctx: AgentContext, args: MatchArgs):
    """The match, if it may be deleted right now. Awaits nothing."""
    place = _require_place(ctx, args.place)
    match = next((m for m in place.matches if match_pattern(m) == args.pattern), None)
    if match is None:
        raise ActionRefused(f"'{args.place}' has no match '{args.pattern}'")
    if place.acquired:
        raise ActionRefused(
            f"'{args.place}' is acquired by {place.acquired}; its matches are left alone"
        )
    _refuse_if_reserved(place)
    hits = matched_resources(_live_resources(ctx), match)
    if hits:
        raise ActionRefused(
            f"'{args.pattern}' currently matches {_plural(len(hits), 'resource')}; it is in use"
        )
    return match


async def _check_match(ctx: AgentContext, args: MatchArgs) -> None:
    _dead_match(ctx, args)
    await _refuse_if_managed(ctx, args.place)


async def _apply_match(ctx: AgentContext, args: MatchArgs) -> str:
    # NetBox is asked first: the look at the lab must be the last thing
    # before the request, with nothing awaited in between.
    await _refuse_if_managed(ctx, args.place)
    match = _dead_match(ctx, args)
    await ctx.client.delete_place_match(args.place, args.pattern, match.rename)
    return f"deleted match '{args.pattern}' from '{args.place}'"


_register(
    Action(
        name="delete_place_match",
        risk="approval",
        summary="Delete a place match (exporter/group/cls[/name]) that currently selects no "
        "resource. Not for boards managed from NetBox.",
        args_model=MatchArgs,
        title=lambda a: f"Delete match '{a.pattern}' from '{a.place}'",
        check=_check_match,
        apply=_apply_match,
    )
)


# --- set_place_tags ---


def _tag_changes(place, args: TagArgs) -> tuple[dict[str, str], list[str]]:
    to_set = {k: v for k, v in sorted(args.set.items()) if place.tags.get(k) != v}
    to_remove = sorted({k for k in args.remove if k in place.tags and k not in args.set})
    return to_set, to_remove


def _needed_tag_changes(ctx: AgentContext, args: TagArgs) -> tuple[dict[str, str], list[str]]:
    to_set, to_remove = _tag_changes(_require_place(ctx, args.place), args)
    if not to_set and not to_remove:
        raise ActionRefused(f"'{args.place}' already has these tags")
    return to_set, to_remove


async def _check_tags(ctx: AgentContext, args: TagArgs) -> None:
    _needed_tag_changes(ctx, args)
    await _refuse_if_managed(ctx, args.place)


async def _apply_tags(ctx: AgentContext, args: TagArgs) -> str:
    await _refuse_if_managed(ctx, args.place)
    to_set, to_remove = _needed_tag_changes(ctx, args)
    # labgrid merges the tags it is given and deletes a tag sent with an empty value.
    await ctx.client.set_place_tags(args.place, {**to_set, **{k: "" for k in to_remove}})
    parts = [f"set {k}={v}" for k, v in to_set.items()] + [f"removed {k}" for k in to_remove]
    return f"tags of '{args.place}': " + ", ".join(parts)


def _canonical_tags(ctx: AgentContext, args: TagArgs) -> TagArgs:
    to_set, to_remove = _needed_tag_changes(ctx, args)
    return TagArgs(place=args.place, set=to_set, remove=to_remove)


def _tags_title(a: TagArgs) -> str:
    parts = [f"{k}={v}" for k, v in a.set.items()] + [f"-{k}" for k in a.remove]
    return f"Change tags of '{a.place}': " + ", ".join(parts)


_register(
    Action(
        name="set_place_tags",
        risk="approval",
        summary="Set and/or remove tags on a place. Other tags are left alone. Not for boards "
        "managed from NetBox.",
        args_model=TagArgs,
        title=_tags_title,
        check=_check_tags,
        apply=_apply_tags,
        canonical=_canonical_tags,
    )
)


# --- cancel_reservation ---


async def _check_reservation(ctx: AgentContext, args: ReservationArgs) -> None:
    _require_connected(ctx)
    try:
        reservations = await ctx.client.get_reservations()
    except Exception as e:
        raise ActionUnavailable(
            f"the coordinator could not list its reservations ({type(e).__name__}: {e})"
        ) from e
    for reservation in reservations:
        if reservation.token == args.token:
            if reservation.state != args.state:
                raise ActionRefused(
                    f"reservation {args.token} was '{args.state}' and is now '{reservation.state}'"
                )
            return
    raise ActionRefused(f"reservation {args.token} no longer exists")


async def _apply_reservation(ctx: AgentContext, args: ReservationArgs) -> str:
    await _check_reservation(ctx, args)
    await ctx.client.cancel_reservation(args.token)
    return f"cancelled reservation {args.token}"


_register(
    Action(
        name="cancel_reservation",
        risk="approval",
        summary="Cancel a reservation, if it is still in the state it was in when proposed.",
        args_model=ReservationArgs,
        title=lambda a: f"Cancel reservation {a.token} (state '{a.state}')",
        check=_check_reservation,
        apply=_apply_reservation,
    )
)


# --- release_place ---


def _proposed_hold(ctx: AgentContext, args: ReleaseArgs):
    """The place, if it is still in the hold the proposal was about."""
    place = _require_place(ctx, args.place)
    # The same tolerance as the dashboard's own release: float noise only. A
    # rounded time could name a later hold by the same holder.
    same_time = place.acquired_at is not None and abs(place.acquired_at - args.acquired_at) < 1e-3
    if place.acquired != args.holder or not same_time:
        raise ActionRefused(
            f"'{args.place}' is in a different hold than the one proposed for release"
        )
    return place


async def _check_release(ctx: AgentContext, args: ReleaseArgs) -> None:
    _proposed_hold(ctx, args)


async def _apply_release(ctx: AgentContext, args: ReleaseArgs) -> str:
    async with ctx.place_store.lock(args.place):
        # Read after the wait for the lock, connection included: what was true
        # before it says nothing about the hold now.
        place = _proposed_hold(ctx, args)
        try:
            released = await release_hold_locked(
                ctx.client,
                ctx.place_store,
                args.place,
                holder=args.holder,
                acquired_at=place.acquired_at,
            )
        except ReleaseNotAnswered as e:
            raise _release_unknown(args.place, e) from e
    if not released:
        raise ActionRefused(f"the hold on '{args.place}' ended before it was released")
    return f"released '{args.place}' from {args.holder}"


def _canonical_release(ctx: AgentContext, args: ReleaseArgs) -> ReleaseArgs:
    # The hold's own time, not the model's copy of it, which may have lost digits.
    place = _proposed_hold(ctx, args)
    return ReleaseArgs(place=args.place, holder=args.holder, acquired_at=place.acquired_at)


_register(
    Action(
        name="release_place",
        risk="approval",
        summary="Release a place from its current holder. Give the holder and acquired_at "
        "exactly as list_places shows them; a newer hold is never released.",
        args_model=ReleaseArgs,
        title=lambda a: f"Release '{a.place}' from {a.holder}",
        check=_check_release,
        apply=_apply_release,
        canonical=_canonical_release,
    )
)


# --- delete_place ---


def _require_unused(ctx: AgentContext, args: PlaceArgs) -> None:
    """Refuse unless the place is free and matches nothing right now. Awaits nothing."""
    place = _require_place(ctx, args.place)
    if place.acquired:
        raise ActionRefused(f"'{args.place}' is acquired by {place.acquired}")
    _refuse_if_reserved(place)
    resources = _live_resources(ctx) if place.matches else []
    hits = sum(len(matched_resources(resources, m)) for m in place.matches)
    if hits:
        raise ActionRefused(f"'{args.place}' still matches {_plural(hits, 'resource')}")


async def _check_delete(ctx: AgentContext, args: PlaceArgs) -> None:
    _require_unused(ctx, args)
    await _refuse_if_managed(ctx, args.place)


async def _apply_delete(ctx: AgentContext, args: PlaceArgs) -> str:
    # labgrid deletes an acquired place without complaint, so the look at the
    # place is the last thing before the request: NetBox is asked first.
    await _refuse_if_managed(ctx, args.place)
    _require_unused(ctx, args)
    await ctx.client.delete_place(args.place)
    await ctx.hold_limits.clear_override(args.place)  # as DELETE /places/{name} does
    return f"deleted place '{args.place}'"


_register(
    Action(
        name="delete_place",
        risk="approval",
        summary="Delete a place that is not acquired and whose matches select no resource. "
        "Not for boards managed from NetBox.",
        args_model=PlaceArgs,
        title=lambda a: f"Delete place '{a.place}'",
        check=_check_delete,
        apply=_apply_delete,
    )
)


# --- Entry points ---


def parse_action(name: str, raw_args: dict) -> tuple[Action, Any]:
    action = ACTIONS.get(name)
    if action is None:
        raise ActionError(f"unknown action '{name}'; known actions: {', '.join(sorted(ACTIONS))}")
    try:
        args = action.args_model.model_validate(raw_args or {})
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'arguments'}: {err['msg']}"
            for err in e.errors()
        )
        raise ActionError(f"invalid arguments for {name}: {problems}") from e
    return action, args


async def _checked(ctx: AgentContext, action: Action, args: Any) -> None:
    """Run the action's check; anything but a verdict means it could not be checked."""
    _require_connected(ctx)
    try:
        await asyncio.wait_for(action.check(ctx, args), APPLY_TIMEOUT)
    except (ActionRefused, ActionError):
        raise
    except asyncio.TimeoutError as e:
        raise ActionUnavailable(
            f"checking took longer than {APPLY_TIMEOUT:.0f}s; the coordinator is not answering"
        ) from e
    except Exception as e:
        logger.warning("check of agent action %s failed: %r", action.name, e)
        raise ActionUnavailable(f"could not be checked ({type(e).__name__}: {e})") from e


async def check_action(ctx: AgentContext, name: str, raw_args: dict) -> str:
    """Validate a proposed action without running it; returns its one-line title."""
    action, args = parse_action(name, raw_args)
    await _checked(ctx, action, args)
    return action.title(args)


async def prepare_action(ctx: AgentContext, name: str, raw_args: dict) -> tuple[str, dict]:
    """Check a proposed action and give it the form it is stored in.

    Returns its title and arguments reduced to the change they make, so that a
    fix is recognised again however the model words it next time.
    """
    action, args = parse_action(name, raw_args)
    await _checked(ctx, action, args)
    if action.canonical is not None:
        args = action.canonical(ctx, args)
    return action.title(args), args.model_dump(mode="json")


async def run_action(ctx: AgentContext, name: str, raw_args: dict, *, actor: str) -> str:
    """Check and apply one action. Returns what was done; raises when refused."""
    action, args = parse_action(name, raw_args)
    await _checked(ctx, action, args)
    try:
        result = await asyncio.wait_for(action.apply(ctx, args), APPLY_TIMEOUT)
    except asyncio.TimeoutError as e:
        raise ActionTimedOut(
            f"the coordinator did not answer within {APPLY_TIMEOUT:.0f}s; the change may or "
            "may not have been applied, check the lab"
        ) from e
    logger.warning("Agent action %s applied for %s: %s", name, actor, result)
    await ctx.recorder.record_event(
        "agent_action_applied",
        place_name=getattr(args, "place", None),
        user=actor,
        details=f"{name}: {result}",
    )
    return result
