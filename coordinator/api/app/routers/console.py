from __future__ import annotations

import asyncio
import logging
import os
import time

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
# Recorded as a recording's end reason, and sent as the websocket close code.
HOLD_ENDED = "hold_ended"
WS_FORBIDDEN = 4403


async def _close_when_hold_ends(app, session, place_name: str, token: HoldToken) -> None:
    """Close *session* once the hold it was opened under is gone.

    The place can be released, force-released or auto-released while the
    console is open, and acquired by someone else afterwards. Their board's
    serial port must not stay attached to this user's terminal.
    """
    unknown_since: float | None = None
    while not session.is_closed:
        await asyncio.sleep(HOLD_CHECK_INTERVAL)
        try:
            state, _ = await hold_state(
                _store(app), app.state.coordinator, settings.api_name, place_name, token=token
            )
        except Exception as e:
            logger.warning("console hold check failed for %s: %s", place_name, e)
            state = HoldState.UNKNOWN
        if state is HoldState.VALID:
            unknown_since = None
            continue
        if state is HoldState.UNKNOWN:
            unknown_since = unknown_since or time.monotonic()
            if time.monotonic() - unknown_since < HOLD_UNKNOWN_GRACE:
                continue
        logger.info("Closing the console of '%s': its hold %s", place_name, state.value)
        session.drop_reason = HOLD_ENDED
        await session.close()
        return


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

    resource = None
    if hasattr(coord, "get_resource"):
        resource = coord.get_resource(place_name, resource_name)
    if resource is None:
        for r in coord.get_resources():
            if r.name == resource_name:
                resource = r
                break
    if resource is None or resource.cls != "NetworkSerialPort":
        await websocket.close(code=1011)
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
        await mgr.drop(place_name, resource_name)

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
        if writer is not None:
            await writer.close()
            if rec_id is not None:
                await rec_store.finish(
                    rec_id, byte_count=writer.byte_count, terminated_reason="error"
                )
        logger.warning("exporter unreachable: %s", e)
        await websocket.close(code=1011)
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
        # By now the place's console may belong to a session of a later hold;
        # that one is not this handler's to close or to put on a timer.
        current = mgr.get(place_name, resource_name)
        if session.drop_reason == HOLD_ENDED:
            if current is session:
                # Finish the recording now rather than after a grace period.
                await mgr.drop(place_name, resource_name)
            try:
                await websocket.close(code=WS_FORBIDDEN)
            except Exception:
                pass  # already gone
            # No grace timer: it exists to give up the place once the console
            # has been closed for a while, and this hold is over or unknown.
        elif current is None or current is session:
            # Tie the timer to this user's hold: by the time it fires the place
            # may have been released and acquired by someone else.
            mgr.arm_grace(place_name, resource_name, hold=token)
