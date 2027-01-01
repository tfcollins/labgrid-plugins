"""PlaceHoldLimitStore: the global default and per-place overrides."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.places.hold_limits import (
    MAX_HOLD_SECONDS,
    MIN_HOLD_SECONDS,
    PlaceHoldLimitStore,
    validate_hold_seconds,
)
from app.recorder import Recorder


@pytest_asyncio.fixture
async def store(tmp_path):
    db = str(tmp_path / "h.db")
    rec = Recorder(db)
    await rec.start()
    yield PlaceHoldLimitStore(db, fallback_default_seconds=28800)
    await rec.stop()


@pytest.mark.asyncio
async def test_default_falls_back_to_config(store):
    assert await store.default_seconds() == 28800


@pytest.mark.asyncio
async def test_stored_default_wins_and_zero_is_kept(store):
    await store.set_default(3600, updated_by="root")
    assert await store.default_seconds() == 3600
    await store.set_default(0, updated_by="root")
    assert await store.default_seconds() == 0


@pytest.mark.asyncio
async def test_overrides_round_trip(store):
    assert await store.overrides() == {}
    await store.set_override("p1", 7200, updated_by="root")
    await store.set_override("p2", 0, updated_by="root")
    await store.set_override("p1", 3600, updated_by="root")
    assert await store.overrides() == {"p1": 3600, "p2": 0}
    await store.clear_override("p1")
    assert await store.overrides() == {"p2": 0}
    await store.clear_override("missing")


@pytest.mark.asyncio
async def test_limit_for_prefers_override(store):
    await store.set_override("p1", 0, updated_by="root")
    assert await store.limit_for("p1") == 0
    assert await store.limit_for("p2") == 28800


@pytest.mark.parametrize("seconds", [0, MIN_HOLD_SECONDS, 28800, MAX_HOLD_SECONDS])
def test_validate_accepts(seconds):
    assert validate_hold_seconds(seconds) == seconds


@pytest.mark.parametrize("seconds", [-1, 1, MIN_HOLD_SECONDS - 1, MAX_HOLD_SECONDS + 1])
def test_validate_rejects(seconds):
    with pytest.raises(ValueError):
        validate_hold_seconds(seconds)
