"""How long a place may stay acquired before it is released for its holder.

One default for every place plus optional per-place overrides. Zero means no limit.
"""

from __future__ import annotations

import time

import aiosqlite

# A limit shorter than a board health check (15 minutes plus teardown) would
# release the place under the check.
MIN_HOLD_SECONDS = 30 * 60
MAX_HOLD_SECONDS = 30 * 24 * 3600


def validate_hold_seconds(seconds: int) -> int:
    """Return *seconds* if it is 0 (no limit) or inside the accepted range."""
    if seconds == 0 or MIN_HOLD_SECONDS <= seconds <= MAX_HOLD_SECONDS:
        return seconds
    raise ValueError(
        f"hold limit must be 0 (no limit) or between {MIN_HOLD_SECONDS} "
        f"and {MAX_HOLD_SECONDS} seconds"
    )


def format_duration(seconds: float) -> str:
    """Compact duration for log and event text: 45m, 9h, 9h 5m, 2d 3h."""
    minutes = int(seconds // 60)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


class PlaceHoldLimitStore:
    """SQLite-backed limits; the tables are created with the recorder's schema."""

    def __init__(self, db_path: str, *, fallback_default_seconds: int):
        self.db_path = db_path
        self.fallback_default_seconds = fallback_default_seconds

    async def default_seconds(self) -> int:
        """The stored default, or the configured one when none was ever saved."""
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute("SELECT max_hold_seconds FROM place_hold_default WHERE id = 1")
            row = await cur.fetchone()
        return row[0] if row else self.fallback_default_seconds

    async def set_default(self, seconds: int, *, updated_by: str | None) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "INSERT INTO place_hold_default (id, max_hold_seconds, updated_at, updated_by) "
                "VALUES (1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET max_hold_seconds = excluded.max_hold_seconds, "
                "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                (seconds, time.time(), updated_by),
            )
            await conn.commit()

    async def overrides(self) -> dict[str, int]:
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                "SELECT place_name, max_hold_seconds FROM place_hold_limits ORDER BY place_name"
            )
            rows = await cur.fetchall()
        return {name: seconds for name, seconds in rows}

    async def set_override(self, place_name: str, seconds: int, *, updated_by: str | None) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "INSERT INTO place_hold_limits "
                "(place_name, max_hold_seconds, updated_at, updated_by) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(place_name) DO UPDATE SET "
                "max_hold_seconds = excluded.max_hold_seconds, "
                "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                (place_name, seconds, time.time(), updated_by),
            )
            await conn.commit()

    async def clear_override(self, place_name: str) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("DELETE FROM place_hold_limits WHERE place_name = ?", (place_name,))
            await conn.commit()

    async def limit_for(self, place_name: str) -> int:
        override = (await self.overrides()).get(place_name)
        return override if override is not None else await self.default_seconds()
