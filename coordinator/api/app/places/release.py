"""Releasing a place on behalf of whoever holds it.

labgrid's ``ReleasePlace`` does not check who is asking: without ``fromuser`` it
releases the place for any holder. Every release the API makes therefore names
the holder it means to release, so a place that changed hands in the meantime
is left alone.
"""

from __future__ import annotations

import asyncio
import logging

from .store import PlaceAcquisitionStore

logger = logging.getLogger(__name__)

# A release that hangs (for example a sync lost with a dropped stream) must not
# block its caller forever.
RELEASE_TIMEOUT = 30.0


class ReleaseNotAnswered(RuntimeError):
    """labgrid did not answer a release in time and the place is still held.

    The request may still be handled later, so the hold may yet end.
    """


def is_api_identity(holder: str | None, api_name: str) -> bool:
    """True when labgrid's holder string is this API's own gRPC session.

    labgrid usually formats it as "<hostname>/<client-name>"; some paths store
    just the client name.
    """
    if not holder:
        return False
    return holder == api_name or holder.endswith("/" + api_name)


def _same_hold(place, holder: str, acquired_at: float | None) -> bool:
    """True when *place* is held by *holder*, since *acquired_at* if that is given."""
    if place is None or place.acquired != holder:
        return False
    return acquired_at is None or place.acquired_at == acquired_at


def _holds(place, holder: str) -> bool:
    return place is not None and place.acquired == holder


async def release_hold(
    client,
    place_store: PlaceAcquisitionStore,
    name: str,
    *,
    holder: str,
    acquired_at: float | None = None,
    timeout: float | None = None,
) -> bool:
    """Release *name* if, and only if, *holder* still holds it.

    *acquired_at* narrows that to one particular hold, so a place the same
    holder released and acquired again is also left alone.

    Returns True when the hold is gone afterwards, False when it had already
    ended or changed hands (nothing is touched then). Raises when labgrid
    refuses or does not answer and the place is still held; the dashboard's
    ownership record is kept in that case.

    labgrid only lets a release name the holder, not a particular hold, and it
    answers "ok" whether or not it released anything. A hold that ends by
    itself in the instant between the check here and labgrid handling the
    request is therefore still reported as released.
    """
    async with place_store.lock(name):
        return await release_hold_locked(
            client, place_store, name, holder=holder, acquired_at=acquired_at, timeout=timeout
        )


async def release_hold_locked(
    client,
    place_store: PlaceAcquisitionStore,
    name: str,
    *,
    holder: str,
    acquired_at: float | None = None,
    timeout: float | None = None,
) -> bool:
    """:func:`release_hold` for a caller that already holds ``place_store.lock(name)``."""
    before = client.get_place(name)
    if not _same_hold(before, holder, acquired_at):
        return False
    limit = RELEASE_TIMEOUT if timeout is None else timeout
    # Nothing is awaited between the check above and sending the request, and
    # labgrid ignores the request if the holder is no longer `holder`.
    try:
        await asyncio.wait_for(client.release_place(name, fromuser=holder), limit)
    except Exception as e:
        # The request can have gone through although its answer did not
        # arrive. Believe that only when the place is known and no longer with
        # this holder; a changed acquire time alone is not enough here, since a
        # reconnect re-reads it.
        after = client.get_place(name)
        if after is None or _holds(after, holder):
            if isinstance(e, asyncio.TimeoutError):
                raise ReleaseNotAnswered(f"labgrid did not answer within {limit:.0f}s") from e
            raise
        logger.warning("Release of '%s' reported %r, but the place is released", name, e)
    else:
        if _same_hold(client.get_place(name), holder, before.acquired_at):
            raise RuntimeError(f"labgrid still reports '{name}' held by {holder}")
    # Acquires through this API wait on the same lock, so the record still
    # belongs to the hold that was just released.
    await place_store.force_release(name)
    return True


async def release_graced_hold(
    client,
    place_store: PlaceAcquisitionStore,
    name: str,
    *,
    api_name: str,
    hold: tuple[int, float] | None,
) -> bool:
    """Give up a dashboard hold whose console has been closed for the grace period.

    *hold* is ``(user id, acquire time)`` of the ownership record the console
    was opened under. All dashboard holds share one labgrid holder name, so
    that record is the only thing telling this user's hold from the next
    user's: if it is gone or belongs to a later hold, nothing is released.
    """
    if hold is None:
        return False
    async with place_store.lock(name):
        record = await place_store.get(name)
        if record is None or (record.user_id, record.acquired_at) != tuple(hold):
            return False
        place = client.get_place(name) if client.connected else None
        if place is None:
            # Not known right now (reconnecting): leave the hold to its owner
            # and to the hold limit rather than guess.
            return False
        if not is_api_identity(place.acquired, api_name):
            # The dashboard's lock is already gone; only the record is left.
            await place_store.force_release(name)
            return False
        return await release_hold_locked(client, place_store, name, holder=place.acquired)
