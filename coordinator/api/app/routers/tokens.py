"""Personal API tokens for the logged-in user.

Tokens authenticate as their owner (same role) via ``Authorization: Bearer <token>``.
The plaintext is returned exactly once, in the create response; only its SHA-256
is stored.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth.dependencies import current_user, require_session_user
from ..auth.store import ApiToken, AuthStore, User

router = APIRouter(tags=["auth"], prefix="/auth/tokens")


def _store(request: Request) -> AuthStore:
    return request.app.state.auth_store


class CreateTokenRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    expires_in_days: int | None = Field(
        default=None, ge=1, le=3650, description="Omit for a token that never expires"
    )


class TokenOut(BaseModel):
    id: int
    name: str
    prefix: str
    created_at: float
    expires_at: float | None
    last_used_at: float | None


class CreatedTokenOut(TokenOut):
    token: str


def _to_out(t: ApiToken) -> TokenOut:
    return TokenOut(
        id=t.id,
        name=t.name,
        prefix=t.prefix,
        created_at=t.created_at,
        expires_at=t.expires_at,
        last_used_at=t.last_used_at,
    )


@router.get("", response_model=list[TokenOut])
async def list_tokens(request: Request, user: User = Depends(current_user)):
    return [_to_out(t) for t in await _store(request).list_api_tokens(user.id)]


@router.post("", status_code=201, response_model=CreatedTokenOut)
async def create_token(
    body: CreateTokenRequest,
    request: Request,
    user: User = Depends(require_session_user),
):
    expires_at = time.time() + body.expires_in_days * 86400 if body.expires_in_days else None
    meta, plaintext = await _store(request).create_api_token(
        user.id, name=body.name, expires_at=expires_at
    )
    return CreatedTokenOut(**_to_out(meta).model_dump(), token=plaintext)


@router.delete("/{token_id}", status_code=204)
async def revoke_token(token_id: int, request: Request, user: User = Depends(current_user)):
    if not await _store(request).delete_api_token(user.id, token_id):
        raise HTTPException(status_code=404, detail="token not found")
