from __future__ import annotations

import asyncio
import logging
import os
import time
from fnmatch import fnmatchcase

import aiosqlite
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..config import settings
from ..console.hold import HoldState, HoldToken, hold_state
from ..console.manager import ConsoleManager
from ..places.store import PlaceAcquisitionStore
from ..recordings.writer import CastWriter

logger = logging.getLogger(__name__)
router = APIRouter(tags=["console"])


def _store(app) -> PlaceAcquisitionStore:
    return app.state.place_acq_store


def _manager(app) -> ConsoleManager:
    return app.state.console_manager


# How often an open console checks that its hold is still in place.
HOLD_CHECK_INTERVAL = 2.0
# How long a console stays open while the hold cannot be checked (the API is
# reconnecting to the coordinator) before it is closed anyway.
HOLD_UNKNOWN_GRACE = 30.0
# Why a session was closed early; stored as its recording's end reason.
HOLD_ENDED = "hold_ended"
HOLD_UNVERIFIED = "hold_unverified"
WS_FORBIDDEN = 4403
WS_TRY_AGAIN_LATER = 1013
SERIAL_CLS = "NetworkSerialPort"


def _renamed(place, resource) -> str | None:
    """The name *place* gives *resource* through a match's rename, if any."""
    for m in place.matches:
        if (
            m.rename
            and fnmatchcase(resource.exporter, m.exporter)
            and fnmatchcase(resource.group, m.group)
            and fnmatchcase(resource.cls, m.cls)
            and (m.name is None or fnmatchcase(resource.name, m.name))
        ):
            return m.rename
    return None


def serial_port_of(coord, place_name: str, resource_name: str):
    """The serial port *resource_name* that the current hold of *place_name* owns.

    Two things in labgrid say so, and both are required:

    - the place lists the resource among those it acquired with its current
      hold. A new place starts with none, and gets them only by acquiring
      resources that nobody else has.
    - the resource is marked with that place's name.

    The mark alone is not enough: it is a name, and it stays on a resource
    whose place was deleted while held, so a new place of the same name would
    inherit it. Matching the resource name alone, or the place's match patterns
    (which any user may edit, and which acquire nothing), would hand out the
    port of a board that someone else holds.
    """
    place = coord.get_place(place_name)
    if place is None:
        return None
    owned = {tuple(path) for path in place.acquired_resources}
    mine = [
        r
        for r in coord.get_resources()
        if r.cls == SERIAL_CLS
        and r.acquired == place_name
        and (r.exporter, r.group, r.cls, r.name) in owned
    ]
    for r in mine:
        if _renamed(place, r) == resource_name:
            return r
    for r in mine:
        if r.name == resource_name:
            return r
    return None


async def _close_when_hold_ends(app, session, place_name: str, token: HoldToken) -> None:
    """Close *session* once the hold it was opened under is gone.

    The place can be released, force-released or auto-released while the
    console is open, and acquired by someone else afterwards. Their board's
    serial port must not stay attached to this user's terminal.
    """
    unknown_since: float | None = None
    while not session.is_closed:
        # The first check comes right away: the hold may have ended between
        # the check at the door and the session being attached.
        try:
            state, _ = await hold_state(
                _store(app), app.state.coordinator, settings.api_name, place_name, token=token
            )
        except Exception as e:
            logger.warning("console hold check failed for %s: %s", place_name, e)
            state = HoldState.UNKNOWN
        if state is HoldState.VALID:
            unknown_since = None
        elif state is HoldState.ENDED:
            logger.info("Closing the console of '%s': its hold has ended", place_name)
            session.drop_reason = HOLD_ENDED
            await session.close()
            return
        else:
            unknown_since = unknown_since or time.monotonic()
            if time.monotonic() - unknown_since >= HOLD_UNKNOWN_GRACE:
                logger.info("Closing the console of '%s': its hold cannot be checked", place_name)
                session.drop_reason = HOLD_UNVERIFIED
                await session.close()
                return
        await asyncio.sleep(HOLD_CHECK_INTERVAL)


@router.websocket("/places/{place_name}/resources/{resource_name}/console")
async def console_ws(websocket: WebSocket, place_name: str, resource_name: str):
    sid = websocket.cookies.get(settings.session_cookie_name)
    auth_store = websocket.app.state.auth_store
    user = await auth_store.resolve_session(sid) if sid else None
    if user is None:
        await websocket.close(code=1008)
        return

    coord = websocket.app.state.coordinator
    # The user must hold the place right now. Anything else, including not
    # being able to tell, is refused.
    state, token = await hold_state(
        _store(websocket.app), coord, settings.api_name, place_name, user_id=user.id
    )
    if state is not HoldState.VALID or token is None:
        await websocket.close(code=WS_FORBIDDEN)
        return

    # ...and the port must be one that place has acquired.
    resource = serial_port_of(coord, place_name, resource_name)
    if resource is None:
        await websocket.close(code=WS_FORBIDDEN)
        return

    host = resource.params.get("host")
    port = resource.params.get("port")
    if host is None or port is None:
        await websocket.close(code=1011)
        return

    mgr = _manager(websocket.app)
    mgr.cancel_grace(place_name, resource_name)

    # A session opened under an earlier hold is not shared with this one.
    stale = mgr.get(place_name, resource_name)
    if stale is not None and not stale.is_closed and stale.hold != token:
        stale.drop_reason = HOLD_ENDED
        await mgr.drop(place_name, resource_name, only=stale)

    rec_store = getattr(websocket.app.state, "recording_store", None)
    existing = mgr.get(place_name, resource_name)
    writer = None
    rec_id = None
    if rec_store is not None and (existing is None or existing.is_closed):
        os.makedirs(settings.recordings_dir, exist_ok=True)
        rec = await rec_store.create(
            place_name=place_name,
            resource_name=resource_name,
            user_id=user.id,
            file_path="",
        )
        rec_id = rec.id
        path = os.path.join(settings.recordings_dir, f"{rec.id}.cast")
        writer = CastWriter(path, title=f"{place_name}/{resource_name}")
        await writer.start()
        async with aiosqlite.connect(rec_store.db_path) as conn:
            await conn.execute("UPDATE recordings SET file_path = ? WHERE id = ?", (path, rec.id))
            await conn.commit()

    try:
        session = await mgr.get_or_create(
            place_name,
            resource_name,
            host=host,
            port=int(port),
            recorder=writer if writer is not None else (existing.recorder if existing else None),
        )
    except OSError as e:
        await _discard_recording(rec_store, writer, rec_id)
        logger.warning("exporter unreachable: %s", e)
        await websocket.close(code=1011)
        return

    if session.hold not in (None, token):
        # A session of another hold was registered while this one was being
        # set up. It is not shared; whoever owns it deals with it.
        await _discard_recording(rec_store, writer, rec_id)
        await websocket.close(code=WS_TRY_AGAIN_LATER)
        return

    if writer is not None and rec_id is not None:
        session.recording_id = rec_id  # type: ignore[attr-defined]
    session.hold = token

    await websocket.accept()
    watch = asyncio.create_task(_close_when_hold_ends(websocket.app, session, place_name, token))
    try:
        await session.run(websocket)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning("console run error: %s", e)
    finally:
        watch.cancel()
        if session.drop_reason == HOLD_ENDED:
            # Finish the recording now rather than after a grace period. By
            # now the place's console may belong to a session of a later hold;
            # `only` leaves that one alone. No grace timer either: it exists to
            # give up the place once the console has been closed for a while,
            # and this hold is over.
            await mgr.drop(place_name, resource_name, only=session)
            await _close(websocket, WS_FORBIDDEN)
        else:
            if session.drop_reason == HOLD_UNVERIFIED:
                await _close(websocket, WS_TRY_AGAIN_LATER)
            current = mgr.get(place_name, resource_name)
            if current is None or current is session:
                # Tie the timer to this user's hold: by the time it fires the
                # place may have been released and acquired by someone else.
                mgr.arm_grace(place_name, resource_name, hold=token)


async def _discard_recording(rec_store, writer, rec_id) -> None:
    """Finish a recording that was prepared for a session that never started."""
    if writer is None:
        return
    await writer.close()
    if rec_id is not None:
        await rec_store.finish(rec_id, byte_count=writer.byte_count, terminated_reason="error")


async def _close(websocket: WebSocket, code: int) -> None:
    try:
        await websocket.close(code=code)
    except Exception:
        pass  # the client is already gone
