"""FastAPI dependencies for authn/authz.

Two credentials are accepted:

* the ``lg_session`` browser cookie (password / OIDC login), and
* a personal API token sent as ``Authorization: Bearer <token>`` (for scripts
  and agents; see ``app/routers/tokens.py``).

If an ``Authorization: Bearer`` header is present it is authoritative: an
invalid token yields 401 even if a valid cookie is also sent. The method that
authenticated the request is recorded on ``request.state.auth_method``
(``"session"`` or ``"token"``).
"""

from __future__ import annotations

from fastapi import HTTPException, Request

from ..config import settings
from .store import AuthStore, User


def _store(request: Request) -> AuthStore:
    return request.app.state.auth_store


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip()


async def optional_user(request: Request) -> User | None:
    token = _bearer_token(request)
    if token is not None:
        user = await _store(request).resolve_api_token(token) if token else None
        if user is not None:
            request.state.auth_method = "token"
        return user
    cookie = request.cookies.get(settings.session_cookie_name)
    if not cookie:
        return None
    user = await _store(request).resolve_session(cookie)
    if user is not None:
        request.state.auth_method = "session"
    return user


async def current_user(request: Request) -> User:
    user = await optional_user(request)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def require_admin(request: Request) -> User:
    user = await current_user(request)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    return user


async def require_session_user(request: Request) -> User:
    """Like ``current_user`` but rejects API-token auth.

    Used for minting new tokens, so a leaked token cannot be used to create
    further (possibly non-expiring) credentials.
    """
    user = await current_user(request)
    if getattr(request.state, "auth_method", None) != "session":
        raise HTTPException(status_code=403, detail="this action requires a browser login")
    return user
