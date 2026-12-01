"""Manual board recovery via the BootZynq7000JTAGRecovery strategy.

Mirrors routers/power.py: ownership-gated, authorizes our labgrid-client
subprocess identity via allow_place, then shells out — here to `adi-lg
recover`, which runs the recovery strategy's transition() against a boot-tier
env yaml we generate for the place. Recovery is DESTRUCTIVE (it reflashes the
SD card) and long-running, so the request blocks for up to RECOVER_TIMEOUT.
"""

from __future__ import annotations

import asyncio
import getpass
import logging
import os
import tempfile
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from ..auth.dependencies import current_user
from ..auth.store import User
from ..config import settings
from ..env_gen import generate_env_yaml, resolve_strategy
from ..places.store import PlaceAcquisitionStore
from .places import _matched_resources

logger = logging.getLogger(__name__)
router = APIRouter(tags=["recover"])

RECOVERY_STRATEGY = "BootZynq7000JTAGRecovery"
RECOVER_TIMEOUT = 1800  # seconds; the SD reflash can take many minutes
_VALID_STATES = {"sd_flash_done", "sd_boot_verified"}
VALID_KUIPER_RELEASES = ("2018_R2", "2019_R1", "2023_R2_P1")
_UPLOAD_CHUNK_BYTES = 1024 * 1024


class RecoverResult(BaseModel):
    place: str
    state: str
    stdout: str
    ok: bool = True


def _place_store(request: Request) -> PlaceAcquisitionStore:
    return request.app.state.place_acq_store


async def _save_custom_image(image: UploadFile) -> str:
    """Persist a raw image under an opaque server-side filename."""
    if Path(image.filename or "").suffix.lower() != ".img":
        raise HTTPException(status_code=422, detail="custom image must have a .img filename")
    upload_dir = Path(settings.recovery_upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    destination = upload_dir / f"{uuid.uuid4().hex}.img"
    written = 0
    try:
        with destination.open("xb") as out:
            while chunk := await image.read(_UPLOAD_CHUNK_BYTES):
                written += len(chunk)
                if written > settings.recovery_upload_max_bytes:
                    raise HTTPException(
                        status_code=413, detail="custom image exceeds upload size limit"
                    )
                out.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await image.close()
    return str(destination)


@router.post("/places/{name}/recover", response_model=RecoverResult)
async def recover_place(
    name: str,
    request: Request,
    user: User = Depends(current_user),
    state: str = Query("sd_flash_done"),
    release: Annotated[str | None, Form()] = None,
    image: Annotated[UploadFile | None, File()] = None,
):
    if state not in _VALID_STATES:
        raise HTTPException(status_code=400, detail=f"invalid state: {state}")

    acq = await _place_store(request).get(name)
    if acq is None:
        raise HTTPException(status_code=409, detail="place not acquired")
    if acq.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail="not the owner")

    client = request.app.state.coordinator
    place = client.get_place(name)
    if place is None:
        raise HTTPException(status_code=404, detail=f"Place '{name}' not found")

    resources = _matched_resources(client, place)
    if resolve_strategy(place.tags, {r.cls for r in resources}) != RECOVERY_STRATEGY:
        raise HTTPException(
            status_code=422, detail=f"place '{name}' does not resolve to {RECOVERY_STRATEGY}"
        )
    try:
        env_yaml = generate_env_yaml(place, resources, tier="boot")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    if bool(release) == (image is not None):
        raise HTTPException(
            status_code=422,
            detail="choose exactly one Kuiper release or one custom image",
        )
    if release and release not in VALID_KUIPER_RELEASES:
        raise HTTPException(status_code=422, detail=f"unsupported Kuiper release: {release}")

    # Authorize the labgrid-client subprocess identity (same trick as power.py).
    subprocess_identity = f"{settings.api_name}/{getpass.getuser()}"
    try:
        await client.allow_place(name, subprocess_identity)
    except Exception as e:
        logger.warning("allow_place(%s, %s) failed: %s", name, subprocess_identity, e)

    env = dict(os.environ)
    env["LG_HOSTNAME"] = settings.api_name
    env["LG_CROSSBAR"] = settings.coordinator_address

    custom_image_path = await _save_custom_image(image) if image is not None else None
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        fh.write(env_yaml)
        config_path = fh.name
    try:
        cmd = [
            "adi-lg",
            "recover",
            "--config",
            config_path,
            "--target",
            "main",
            "--state",
            state,
        ]
        if release:
            cmd.extend(["--release", release, "--cache-path", settings.recovery_release_cache_dir])
        if custom_image_path:
            cmd.extend(["--sd-image", custom_image_path])
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=RECOVER_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()  # reap the killed child so it doesn't linger as a zombie
            raise HTTPException(status_code=504, detail="recovery timed out") from None
    finally:
        try:
            os.unlink(config_path)
        except OSError:
            pass
        if custom_image_path:
            Path(custom_image_path).unlink(missing_ok=True)

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        logger.warning("recover %s failed: %s", name, stderr or stdout)
        raise HTTPException(status_code=502, detail=stderr or stdout or "adi-lg recover failed")
    return RecoverResult(place=name, state=state, stdout=stdout)
