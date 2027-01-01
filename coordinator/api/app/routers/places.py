import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from ..auth.dependencies import current_user, require_admin
from ..auth.store import User
from ..config import settings
from ..env_gen import generate_env_yaml
from ..models import (
    AddMatchRequest,
    CreatePlaceRequest,
    PlaceModel,
    PlaceTimeoutsModel,
    SetCommentRequest,
    SetDefaultPlaceTimeoutRequest,
    SetPlaceTimeoutRequest,
    SetTagsRequest,
)
from ..netbox import PlaceNetBoxResponse
from ..places.hold_limits import PlaceHoldLimitStore, validate_hold_seconds
from ..places.release import is_api_identity, release_hold_locked
from ..places.store import PlaceAcquisitionStore

logger = logging.getLogger(__name__)

router = APIRouter(tags=["places"])


def _get_client(request: Request):
    return request.app.state.coordinator


def _place_store(request: Request) -> PlaceAcquisitionStore:
    return request.app.state.place_acq_store


def _hold_limits(request: Request) -> PlaceHoldLimitStore:
    return request.app.state.place_hold_limits


def _checked_hold_seconds(seconds: int) -> int:
    try:
        return validate_hold_seconds(seconds)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


async def _hydrate_owner(request: Request, p):
    acq = await _place_store(request).get(p.name)
    # An ownership record only means something while the dashboard's own
    # session holds the labgrid lock; otherwise it is a leftover.
    if acq is None or not is_api_identity(p.acquired, settings.api_name):
        p.acquired_username = None
    else:
        u = await request.app.state.auth_store.get_user_by_id(acq.user_id)
        p.acquired_username = u.username if u else None
    return p


@router.get("/places", response_model=list[PlaceModel])
async def list_places(request: Request):
    places = _get_client(request).get_places()
    return [await _hydrate_owner(request, p) for p in places]


@router.get("/places/{name}", response_model=PlaceModel)
async def get_place(name: str, request: Request):
    place = _get_client(request).get_place(name)
    if place is None:
        raise HTTPException(status_code=404, detail=f"Place '{name}' not found")
    return await _hydrate_owner(request, place)


@router.get("/places/{name}/netbox", response_model=PlaceNetBoxResponse)
async def get_place_netbox(name: str, request: Request):
    """The NetBox device named after this place: rack, IP, and power and console cabling."""
    if _get_client(request).get_place(name) is None:
        raise HTTPException(status_code=404, detail=f"Place '{name}' not found")
    netbox = getattr(request.app.state, "netbox", None)
    if netbox is None:
        return PlaceNetBoxResponse(configured=False)
    return await netbox.get_place_info(name)


@router.post("/places", status_code=201)
async def create_place(
    body: CreatePlaceRequest, request: Request, _user: User = Depends(current_user)
):
    await _get_client(request).add_place(body.name)
    return {"name": body.name}


@router.delete("/places/{name}", status_code=204)
async def delete_place(name: str, request: Request, _user: User = Depends(current_user)):
    await _get_client(request).delete_place(name)
    await _hold_limits(request).clear_override(name)


# How long to wait for labgrid to answer an acquire.
ACQUIRE_TIMEOUT = 30.0


# How long a timed-out acquire is followed before its record is given up on.
LATE_ACQUIRE_WAIT = 300.0

# Follow-ups of acquires that outlived their request. Referenced here so they
# are not garbage collected while they wait.
_late_acquires: set[asyncio.Future] = set()


def _retrieve_exception(call: asyncio.Future) -> None:
    """Keeps asyncio from reporting a failure nobody waited for; it is handled elsewhere."""
    if not call.cancelled():
        call.exception()


async def _settle_late_acquire(
    call: asyncio.Future,
    place_store: PlaceAcquisitionStore,
    client,
    name: str,
    record: tuple[int, float],
) -> None:
    """Follow an acquire whose request timed out.

    The ownership record was kept for the case that labgrid completes the
    acquire. If it turns out not to, the record has to go: the console route
    trusts it, and the place may by then be held by someone else.
    """
    done, _ = await asyncio.wait({call}, timeout=LATE_ACQUIRE_WAIT)
    if not done:
        outcome = f"still unanswered after {LATE_ACQUIRE_WAIT:.0f}s"
    elif call.cancelled():
        outcome = "was cancelled"
    elif call.exception() is not None:
        outcome = f"failed: {call.exception()}"
    else:
        outcome = "completed"
    logger.warning("Acquire of '%s' %s, after its request timed out", name, outcome)

    async with place_store.lock(name):
        current = await place_store.get(name)
        if current is None or (current.user_id, current.acquired_at) != record:
            return  # released, or claimed anew, in the meantime
        place = client.get_place(name) if client.connected else None
        if place is not None and not is_api_identity(place.acquired, settings.api_name):
            logger.warning(
                "Dropping the ownership record of '%s': the acquire did not happen", name
            )
            await place_store.force_release(name)


@router.post("/places/{name}/acquire")
async def acquire_place(
    name: str,
    request: Request,
    user: User = Depends(current_user),
):
    place_store = _place_store(request)
    client = _get_client(request)
    async with place_store.lock(name):
        place = client.get_place(name) if client.connected else None
        ours = place is not None and is_api_identity(place.acquired, settings.api_name)
        if place is not None and not ours:
            # An ownership record without the dashboard's lock on the place is
            # a leftover of a hold that has ended; it must not block anyone.
            await place_store.force_release(name)
        try:
            record, created = await place_store.claim(name, user.id)
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        if ours:
            # The dashboard's session already holds the place: the caller
            # acquired it before (a repeated request), or the hold had lost
            # its record and the caller takes it over. Asking labgrid again
            # would only be refused.
            if created:
                logger.warning("Place '%s' was held without an owner; now %s", name, user.username)
            return {"acquired": name, "user": user.username}
        # Bounded, because the place's lock is held and a call that never
        # returns would block every later acquire and release of this place.
        # Shielded, because cancelling the request can stop labgrid halfway
        # through: the place taken for the dashboard but never announced.
        call = asyncio.ensure_future(client.acquire_place(name))
        call.add_done_callback(_retrieve_exception)
        try:
            await asyncio.wait_for(asyncio.shield(call), ACQUIRE_TIMEOUT)
        except Exception as e:
            timed_out = not call.done()
            after = client.get_place(name) if client.connected else None
            if after is not None and is_api_identity(after.acquired, settings.api_name):
                # The answer was lost, but labgrid did acquire the place for
                # the dashboard. Keep the record, or the hold has no owner.
                logger.warning("Acquire of '%s' reported %r, but the place is acquired", name, e)
                return {"acquired": name, "user": user.username}
            if timed_out:
                # The request is still on its way. Keep the record for now: if
                # labgrid completes the acquire, the place is this user's. The
                # follow-up drops the record if it does not.
                follow_up = asyncio.ensure_future(
                    _settle_late_acquire(
                        call, place_store, client, name, (record.user_id, record.acquired_at)
                    )
                )
                _late_acquires.add(follow_up)
                follow_up.add_done_callback(_late_acquires.discard)
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"labgrid acquire failed: no answer within {ACQUIRE_TIMEOUT:.0f}s; "
                        "it may still complete"
                    ),
                ) from e
            if created:
                await place_store.force_release(name)
            detail = str(e) or type(e).__name__
            raise HTTPException(status_code=502, detail=f"labgrid acquire failed: {detail}") from e
    return {"acquired": name, "user": user.username}


def _same_time(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) < 1e-3


@router.post("/places/{name}/release")
async def release_place(
    name: str,
    request: Request,
    user: User = Depends(current_user),
    force: bool = False,
    expected_holder: str | None = None,
    expected_acquired_at: float | None = None,
):
    """Release a place.

    Without ``force`` only the dashboard user who acquired the place may release
    it. With ``force`` an admin releases it for any holder. ``expected_holder``
    and ``expected_acquired_at`` make that conditional on the hold the admin
    saw: the holder name alone cannot tell two dashboard users apart.
    """
    place_store = _place_store(request)
    client = _get_client(request)

    if force and user.role != "admin":
        raise HTTPException(status_code=403, detail="force release requires admin")

    async with place_store.lock(name):
        owner = await place_store.get(name)
        # Read after the last await, so the decision below and the release
        # request are made on the same view of the place.
        place = client.get_place(name)
        if place is None:
            raise HTTPException(status_code=404, detail=f"Place '{name}' not found")
        holder = place.acquired

        if force:
            if not holder:
                # Nothing to release on labgrid; drop a leftover ownership record.
                await place_store.force_release(name)
                raise HTTPException(status_code=409, detail=f"place '{name}' is not acquired")
            if expected_holder is not None and holder != expected_holder:
                raise HTTPException(
                    status_code=409,
                    detail=f"place '{name}' is now held by {holder}, not {expected_holder}",
                )
            if expected_acquired_at is not None and not _same_time(
                place.acquired_at, expected_acquired_at
            ):
                raise HTTPException(
                    status_code=409,
                    detail=f"place '{name}' was released and acquired again; check who holds it now",
                )
        else:
            # labgrid releases a place for whoever asks, so ownership is decided
            # here: only the dashboard user on record may release.
            if owner is None and not holder:
                raise HTTPException(status_code=409, detail=f"place '{name}' is not acquired")
            if owner is None or owner.user_id != user.id:
                raise HTTPException(status_code=403, detail="not the owner")
            if not is_api_identity(holder, settings.api_name):
                # The record is stale: the dashboard's lock is gone and the place
                # is free or held by someone else. Clear the record, touch nothing.
                await place_store.release(name, user_id=user.id)
                return {"released": name}

        try:
            released = await release_hold_locked(
                client, place_store, name, holder=holder, acquired_at=place.acquired_at
            )
        except Exception as e:
            # Don't lie to the caller about success: surface the failure so they
            # can retry or escalate. The ownership record is kept.
            logger.warning("labgrid release failed for %s: %s", name, e)
            detail = str(e) or type(e).__name__
            raise HTTPException(status_code=502, detail=f"labgrid release failed: {detail}") from e
    if not released:
        raise HTTPException(
            status_code=409, detail=f"place '{name}' changed hands before it could be released"
        )

    if force:
        recorder = getattr(request.app.state, "recorder", None)
        if recorder is not None:
            await recorder.record_event(
                "place_force_released",
                place_name=name,
                user=user.username,
                details=f"was held by {holder}",
            )
    return {"released": name}


@router.get("/place-timeouts", response_model=PlaceTimeoutsModel)
async def get_place_timeouts(request: Request):
    """How long places may stay acquired: the default and the per-place overrides."""
    limits = _hold_limits(request)
    return PlaceTimeoutsModel(
        default_seconds=await limits.default_seconds(), overrides=await limits.overrides()
    )


@router.put("/place-timeouts/default", response_model=PlaceTimeoutsModel)
async def set_default_place_timeout(
    body: SetDefaultPlaceTimeoutRequest, request: Request, admin: User = Depends(require_admin)
):
    await _hold_limits(request).set_default(
        _checked_hold_seconds(body.seconds), updated_by=admin.username
    )
    return await get_place_timeouts(request)


@router.put("/places/{name}/timeout", response_model=PlaceTimeoutsModel)
async def set_place_timeout(
    name: str,
    body: SetPlaceTimeoutRequest,
    request: Request,
    admin: User = Depends(require_admin),
):
    if _get_client(request).get_place(name) is None:
        raise HTTPException(status_code=404, detail=f"Place '{name}' not found")
    limits = _hold_limits(request)
    if body.seconds is None:
        await limits.clear_override(name)
    else:
        await limits.set_override(
            name, _checked_hold_seconds(body.seconds), updated_by=admin.username
        )
    return await get_place_timeouts(request)


@router.put("/places/{name}/tags")
async def set_place_tags(
    name: str, body: SetTagsRequest, request: Request, _user: User = Depends(current_user)
):
    await _get_client(request).set_place_tags(name, body.tags)

    # Automatically synchronize catalog if new board or carrier tags are added
    catalog = getattr(request.app.state, "catalog", None)
    if catalog is not None:
        db_board = body.tags.get("daughter-board")
        carrier = body.tags.get("carrier")
        if db_board:
            from ..catalog import BoardCarrier, BoardEntry, save_catalog

            resolved = catalog.lookup(db_board)
            updated = False
            if resolved is None:
                carriers = {}
                if carrier:
                    carriers[carrier] = BoardCarrier()
                entry = BoardEntry(image="2023_R2_P1", carriers=carriers)
                catalog.boards[db_board] = entry
                updated = True
            else:
                canonical_key, entry = resolved
                if carrier and carrier not in entry.carriers:
                    entry.carriers[carrier] = BoardCarrier()
                    updated = True

            if updated:
                try:
                    save_catalog(catalog, settings.board_catalog_path)
                    logger.info("Automatically updated catalog for new board/carrier: %s", db_board)
                except Exception as e:
                    logger.error("Failed to automatically save board catalog: %s", e)

    return {"name": name, "tags": body.tags}


@router.put("/places/{name}/comment")
async def set_place_comment(
    name: str, body: SetCommentRequest, request: Request, _user: User = Depends(current_user)
):
    await _get_client(request).set_place_comment(name, body.comment)
    return {"name": name, "comment": body.comment}


@router.post("/places/{name}/matches")
async def add_place_match(
    name: str, body: AddMatchRequest, request: Request, _user: User = Depends(current_user)
):
    await _get_client(request).add_place_match(name, body.pattern, body.rename)
    return {"name": name, "pattern": body.pattern}


@router.delete("/places/{name}/matches")
async def delete_place_match(
    name: str, body: AddMatchRequest, request: Request, _user: User = Depends(current_user)
):
    await _get_client(request).delete_place_match(name, body.pattern, body.rename)
    return {"name": name, "pattern": body.pattern}


@router.get("/places/{name}/env-yaml")
async def get_env_yaml(name: str, request: Request, tier: str = "shell"):
    """Generate a labgrid client env yaml for this place."""
    client = _get_client(request)
    place = client.get_place(name)
    if place is None:
        raise HTTPException(status_code=404, detail=f"Place '{name}' not found")

    try:
        resources = _matched_resources(client, place)
        content = generate_env_yaml(place, resources, tier)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    return Response(
        content=content.encode("utf-8"),
        media_type="application/x-yaml; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}.yaml"'},
    )


def _matched_resources(client, place) -> list:
    """Return all resources matching the place's match rules."""
    all_resources = client.get_resources()
    matched = []
    for r in all_resources:
        for m in place.matches:
            exp_ok = m.exporter == "*" or m.exporter == r.exporter
            grp_ok = m.group == "*" or m.group == r.group
            cls_ok = m.cls == "*" or m.cls == r.cls
            name_ok = not m.name or m.name == r.name
            if exp_ok and grp_ok and cls_ok and name_ok:
                matched.append(r)
                break
    return matched
