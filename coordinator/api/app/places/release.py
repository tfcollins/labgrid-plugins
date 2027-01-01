"""Releasing a place on behalf of whoever holds it.

labgrid's ``ReleasePlace`` does not check who is asking: without ``fromuser`` it
releases the place for any holder. Every release the API makes therefore names
the holder it means to release, so a place that changed hands in the meantime
is left alone.
"""

from __future__ import annotations

import asyncio
import time

from .store import PlaceAcquisitionStore

# A release that hangs (for example a sync lost with a dropped stream) must not
# block its caller forever.
RELEASE_TIMEOUT = 30.0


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

    Returns True when that hold was released, False when it had already ended
    or changed hands (nothing is touched then). Raises when labgrid refuses or
    does not answer; the dashboard's ownership record is kept in that case.
    """
    before = client.get_place(name)
    if not _same_hold(before, holder, acquired_at):
        return False
    # Ownership rows written from here on belong to a later hold.
    cutoff = time.time()
    # Nothing is awaited between the check above and sending the request, and
    # labgrid ignores the request if the holder is no longer `holder`.
    await asyncio.wait_for(
        client.release_place(name, fromuser=holder),
        RELEASE_TIMEOUT if timeout is None else timeout,
    )

    if _same_hold(client.get_place(name), holder, before.acquired_at):
        raise RuntimeError(f"labgrid still reports '{name}' held by {holder}")
    await place_store.force_release(name, acquired_before=cutoff)
    return True
