"""Tests for POST /api/places/{name}/recover.

Stubs out resolve_strategy + generate_env_yaml on the recovery module and
puts a fake `adi-lg` on PATH so no real coordinator or hardware is needed.
"""

import asyncio
import os
import stat

import pytest

import app.routers.recovery as recovery


@pytest.fixture(autouse=True)
def _stub_strategy_and_env(monkeypatch, tmp_path):
    monkeypatch.setattr(
        recovery, "resolve_strategy", lambda tags, classes: recovery.RECOVERY_STRATEGY
    )
    monkeypatch.setattr(
        recovery, "generate_env_yaml", lambda place, resources, tier: "targets: {}\n"
    )
    fake = tmp_path / "adi-lg"
    fake.write_text('#!/bin/sh\necho recovered "$@"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")


def test_recover_requires_auth(authed_lifespan_client):
    r = authed_lifespan_client.post("/api/places/vcu118-lab1/recover")
    assert r.status_code == 401


def test_recover_not_acquired(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    # alice did NOT acquire the place
    r = c.post("/api/places/vcu118-lab1/recover")
    assert r.status_code == 409


def test_recover_non_owner_forbidden(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    from app.auth.store import AuthStore as _AS

    loop = asyncio.new_event_loop()
    alice = loop.run_until_complete(
        _AS(c.app.state.place_acq_store.db_path).get_user_by_username("alice")
    )
    loop.run_until_complete(c.app.state.place_acq_store.acquire("vcu118-lab1", alice.id))
    loop.close()
    # bob (non-admin) tries to recover alice's place
    c.post("/api/auth/logout")
    c.login("bob")
    r = c.post("/api/places/vcu118-lab1/recover")
    assert r.status_code == 403


def test_recover_requires_one_image_source(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    import asyncio

    from app.auth.store import AuthStore as _AS

    loop = asyncio.new_event_loop()
    alice = loop.run_until_complete(
        _AS(c.app.state.place_acq_store.db_path).get_user_by_username("alice")
    )
    loop.run_until_complete(c.app.state.place_acq_store.acquire("vcu118-lab1", alice.id))
    loop.close()
    r = c.post("/api/places/vcu118-lab1/recover")
    assert r.status_code == 422


def test_recover_admin_can_use_a_release(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    import asyncio

    from app.auth.store import AuthStore as _AS

    loop = asyncio.new_event_loop()
    alice = loop.run_until_complete(
        _AS(c.app.state.place_acq_store.db_path).get_user_by_username("alice")
    )
    loop.run_until_complete(c.app.state.place_acq_store.acquire("vcu118-lab1", alice.id))
    loop.close()
    c.post("/api/auth/logout")
    c.login("root", role="admin")
    r = c.post("/api/places/vcu118-lab1/recover", data={"release": "2023_R2_P1"})
    assert r.status_code == 200


def test_recover_invalid_state(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    import asyncio

    from app.auth.store import AuthStore as _AS

    loop = asyncio.new_event_loop()
    alice = loop.run_until_complete(
        _AS(c.app.state.place_acq_store.db_path).get_user_by_username("alice")
    )
    loop.run_until_complete(c.app.state.place_acq_store.acquire("vcu118-lab1", alice.id))
    loop.close()
    r = c.post("/api/places/vcu118-lab1/recover?state=shell")
    assert r.status_code == 400


def test_recover_wrong_strategy_422(authed_lifespan_client, monkeypatch):
    c = authed_lifespan_client
    c.login("alice")
    import asyncio

    from app.auth.store import AuthStore as _AS

    loop = asyncio.new_event_loop()
    alice = loop.run_until_complete(
        _AS(c.app.state.place_acq_store.db_path).get_user_by_username("alice")
    )
    loop.run_until_complete(c.app.state.place_acq_store.acquire("vcu118-lab1", alice.id))
    loop.close()
    # Override resolve_strategy to return None (wrong strategy)
    monkeypatch.setattr(recovery, "resolve_strategy", lambda tags, classes: None)
    r = c.post("/api/places/vcu118-lab1/recover")
    assert r.status_code == 422


def _acquire_as_alice(client):
    client.login("alice")
    from app.auth.store import AuthStore as _AS

    loop = asyncio.new_event_loop()
    alice = loop.run_until_complete(
        _AS(client.app.state.place_acq_store.db_path).get_user_by_username("alice")
    )
    loop.run_until_complete(client.app.state.place_acq_store.acquire("vcu118-lab1", alice.id))
    loop.close()


def test_recover_passes_selected_release(authed_lifespan_client, monkeypatch):
    _acquire_as_alice(authed_lifespan_client)
    seen = {}

    async def fake_exec(*command, **_kwargs):
        seen["command"] = command

        class Proc:
            returncode = 0

            async def communicate(self):
                return b"ok", b""

        return Proc()

    monkeypatch.setattr(recovery.asyncio, "create_subprocess_exec", fake_exec)
    response = authed_lifespan_client.post(
        "/api/places/vcu118-lab1/recover", data={"release": "2019_R1"}
    )
    assert response.status_code == 200
    assert seen["command"][-4:] == (
        "--release",
        "2019_R1",
        "--cache-path",
        recovery.settings.recovery_release_cache_dir,
    )


def test_recover_rejects_both_image_sources(authed_lifespan_client):
    _acquire_as_alice(authed_lifespan_client)
    response = authed_lifespan_client.post(
        "/api/places/vcu118-lab1/recover",
        data={"release": "2019_R1"},
        files={"image": ("custom.img", b"image data", "application/octet-stream")},
    )
    assert response.status_code == 422


def test_recover_rejects_oversized_multipart_before_auth(authed_lifespan_client, monkeypatch):
    monkeypatch.setattr(recovery.settings, "recovery_upload_max_bytes", 1)
    response = authed_lifespan_client.post(
        "/api/places/vcu118-lab1/recover",
        files={"image": ("custom.img", b"image data", "application/octet-stream")},
        headers={"content-length": str(1024 * 1024 + 2)},
    )
    assert response.status_code == 413


def test_recover_writes_and_removes_custom_image(authed_lifespan_client, monkeypatch, tmp_path):
    _acquire_as_alice(authed_lifespan_client)
    monkeypatch.setattr(recovery.settings, "recovery_upload_dir", str(tmp_path))
    seen = {}

    async def fake_exec(*command, **_kwargs):
        seen["image"] = command[command.index("--sd-image") + 1]
        assert open(seen["image"], "rb").read() == b"image data"

        class Proc:
            returncode = 0

            async def communicate(self):
                return b"ok", b""

        return Proc()

    monkeypatch.setattr(recovery.asyncio, "create_subprocess_exec", fake_exec)
    response = authed_lifespan_client.post(
        "/api/places/vcu118-lab1/recover",
        files={"image": ("custom.img", b"image data", "application/octet-stream")},
    )
    assert response.status_code == 200
    assert not os.path.exists(seen["image"])


def test_recover_rejects_non_image_upload(authed_lifespan_client):
    _acquire_as_alice(authed_lifespan_client)
    response = authed_lifespan_client.post(
        "/api/places/vcu118-lab1/recover",
        files={"image": ("bad.zip", b"zip", "application/zip")},
    )
    assert response.status_code == 422
