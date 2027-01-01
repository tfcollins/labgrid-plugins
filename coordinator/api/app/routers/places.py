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
from ..places.release import force_release_place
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
    if acq is None:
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


@router.post("/places/{name}/acquire")
async def acquire_place(
    name: str,
    request: Request,
    user: User = Depends(current_user),
):
    place_store = _place_store(request)
    try:
        await place_store.acquire(name, user.id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    try:
        await _get_client(request).acquire_place(name)
    except Exception as e:
        await place_store.force_release(name)
        raise HTTPException(status_code=502, detail=f"labgrid acquire failed: {e}") from e
    return {"acquired": name, "user": user.username}


@router.post("/places/{name}/release")
async def release_place(
    name: str,
    request: Request,
    user: User = Depends(current_user),
    force: bool = False,
):
    place_store = _place_store(request)
    client = _get_client(request)

    if force and user.role != "admin":
        raise HTTPException(status_code=403, detail="force release requires admin")
    if not force:
        try:
            await place_store.release(name, user_id=user.id)
        except PermissionError as e:
            raise HTTPException(status_code=403, detail="not the owner") from e

    try:
        if force:
            holder = await force_release_place(
                client, place_store, name, api_name=settings.api_name
            )
        else:
            # The API's own gRPC session holds the lock; labgrid checks that
            # session, so no fromuser is needed.
            await client.release_place(name)
    except Exception as e:
        # Don't lie to the caller about success: surface the failure so they
        # can retry or escalate. The DB row is already gone, so this is a
        # divergence the user needs to know about.
        logger.warning("labgrid release failed for %s: %s", name, e)
        raise HTTPException(
            status_code=502,
            detail=f"DB record cleared but labgrid release failed: {e}",
        ) from e

    if force:
        recorder = getattr(request.app.state, "recorder", None)
        if recorder is not None:
            await recorder.record_event(
                "place_force_released",
                place_name=name,
                user=user.username,
                details=f"was held by {holder}" if holder else None,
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
