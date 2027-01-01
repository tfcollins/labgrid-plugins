"""Releasing a place on behalf of whoever holds it."""

from __future__ import annotations

from .store import PlaceAcquisitionStore


def is_api_identity(holder: str | None, api_name: str) -> bool:
    """True when labgrid's holder string is this API's own gRPC session.

    labgrid usually formats it as "<hostname>/<client-name>"; some paths store
    just the client name.
    """
    if not holder:
        return False
    return holder == api_name or holder.endswith("/" + api_name)


async def force_release_place(
    client, place_store: PlaceAcquisitionStore, name: str, *, api_name: str
) -> str | None:
    """Drop the dashboard's ownership record and release the place on labgrid.

    Returns the holder that was released, or None when the place was not held.
    labgrid checks the caller's session when the API itself holds the lock, so
    ``fromuser`` is passed only for a lock held by some other identity.
    """
    await place_store.force_release(name)
    place = client.get_place(name)
    holder = place.acquired if place else None
    fromuser = holder if holder and not is_api_identity(holder, api_name) else None
    await client.release_place(name, fromuser=fromuser)
    return holder
