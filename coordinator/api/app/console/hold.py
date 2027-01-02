"""Which place hold a console session belongs to, and whether it is still in place.

A dashboard user may use a place's serial console while they hold the place:
the ownership record names them *and* the dashboard's own labgrid session holds
the lock. The record alone is not enough. It can outlive its hold, and the
place may by then be free or held by someone else.
"""

from __future__ import annotations

import enum

from ..places.release import is_api_identity
from ..places.store import PlaceAcquisitionStore

# (user id, acquire time of the ownership record): one particular dashboard hold.
HoldToken = tuple[int, float]


class HoldState(enum.Enum):
    VALID = "valid"
    ENDED = "ended"
    # The coordinator's view of the place is not available (reconnecting).
    UNKNOWN = "unknown"


async def hold_state(
    place_store: PlaceAcquisitionStore,
    client,
    api_name: str,
    place_name: str,
    *,
    user_id: int | None = None,
    token: HoldToken | None = None,
) -> tuple[HoldState, HoldToken | None]:
    """State of the dashboard hold on *place_name*, and its token when there is one.

    *user_id* asks for a hold owned by that user; *token* for that very hold.
    """
    if user_id is None and token is None:
        raise ValueError("hold_state needs the user or the hold to check for")
    record = await place_store.get(place_name)
    if record is None:
        return HoldState.ENDED, None
    found = (record.user_id, record.acquired_at)
    if user_id is not None and record.user_id != user_id:
        return HoldState.ENDED, None
    if token is not None and found != tuple(token):
        return HoldState.ENDED, None
    place = client.get_place(place_name) if client.connected else None
    if place is None:
        return HoldState.UNKNOWN, found
    if not is_api_identity(place.acquired, api_name):
        return HoldState.ENDED, None
    return HoldState.VALID, found
