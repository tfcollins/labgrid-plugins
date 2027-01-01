"""Background loop that releases places held longer than their limit."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .hold_limits import PlaceHoldLimitStore, format_duration
from .release import force_release_place
from .store import PlaceAcquisitionStore

logger = logging.getLogger(__name__)


class PlaceHoldEnforcer:
    def __init__(
        self,
        client: Any,
        limits: PlaceHoldLimitStore,
        place_store: PlaceAcquisitionStore,
        *,
        api_name: str,
        recorder: Any | None = None,
        check_interval: float = 60.0,
    ):
        self.client = client
        self.limits = limits
        self.place_store = place_store
        self.api_name = api_name
        self.recorder = recorder
        self.check_interval = check_interval
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run_loop())
            logger.info("Place hold enforcer started (every %.0fs).", self.check_interval)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Place hold check failed: %s", e, exc_info=True)
            await asyncio.sleep(self.check_interval)

    async def check_once(self, now: float | None = None) -> list[str]:
        """Release every place held past its limit; return the names released."""
        # A disconnected client has an empty or stale cache.
        if not self.client.connected:
            return []
        now = time.time() if now is None else now
        default = await self.limits.default_seconds()
        overrides = await self.limits.overrides()

        released: list[str] = []
        for place in self.client.get_places():
            if not place.acquired or place.acquired_at is None:
                continue
            limit = overrides.get(place.name, default)
            held = now - place.acquired_at
            if limit <= 0 or held < limit:
                continue

            holder = place.acquired
            detail = f"held {format_duration(held)}, limit {format_duration(limit)}"
            try:
                await force_release_place(
                    self.client, self.place_store, place.name, api_name=self.api_name
                )
            except Exception as e:
                logger.warning(
                    "Auto-release of '%s' (%s by %s) failed: %s", place.name, detail, holder, e
                )
                continue
            logger.warning("Auto-released place '%s': %s by %s", place.name, detail, holder)
            if self.recorder is not None:
                await self.recorder.record_event(
                    "place_auto_released", place_name=place.name, user=holder, details=detail
                )
            released.append(place.name)
        return released
