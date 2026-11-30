"""SQLite-backed user and session storage."""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass

import aiosqlite

from .passwords import hash_password


@dataclass
class User:
    id: int
    username: str
    password_hash: str | None
    role: str
    oidc_subject: str | None
    created_at: float
    disabled_at: float | None


def _row_to_user(row) -> User:
    return User(
        id=row[0],
        username=row[1],
        password_hash=row[2],
        role=row[3],
        oidc_subject=row[4],
        created_at=row[5],
        disabled_at=row[6],
    )


_USER_COLS = "id, username, password_hash, role, oidc_subject, created_at, disabled_at"

# Personal API tokens: ``lgp_`` + 43 urlsafe chars (256 bits). Only the SHA-256
# of the plaintext is stored -- the token is high-entropy random, so a slow
# password hash adds nothing and would prevent the indexed lookup.
API_TOKEN_PREFIX = "lgp_"
_TOKEN_DISPLAY_LEN = len(API_TOKEN_PREFIX) + 6


def hash_api_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class ApiToken:
    id: int
    user_id: int
    name: str
    prefix: str
    created_at: float
    expires_at: float | None
    last_used_at: float | None


_TOKEN_COLS = "id, user_id, name, prefix, created_at, expires_at, last_used_at"


def _row_to_token(row) -> ApiToken:
    return ApiToken(
        id=row[0],
        user_id=row[1],
        name=row[2],
        prefix=row[3],
        created_at=row[4],
        expires_at=row[5],
        last_used_at=row[6],
    )


class AuthStore:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def create_user(
        self,
        *,
        username: str,
        password: str | None,
        role: str,
        oidc_subject: str | None = None,
    ) -> User:
        if role not in ("admin", "user"):
            raise ValueError(f"invalid role: {role}")
        ph = hash_password(password) if password else None
        now = time.time()
        async with aiosqlite.connect(self.db_path) as conn:
            try:
                cur = await conn.execute(
                    "INSERT INTO users (username, password_hash, role, oidc_subject, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (username, ph, role, oidc_subject, now),
                )
                await conn.commit()
                uid = cur.lastrowid
            except aiosqlite.IntegrityError as e:
                raise ValueError(f"username or oidc_subject already exists: {e}") from e
            cur = await conn.execute(f"SELECT {_USER_COLS} FROM users WHERE id = ?", (uid,))
            row = await cur.fetchone()
        return _row_to_user(row)

    async def get_user_by_id(self, user_id: int) -> User | None:
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(f"SELECT {_USER_COLS} FROM users WHERE id = ?", (user_id,))
            row = await cur.fetchone()
        return _row_to_user(row) if row else None

    async def get_user_by_username(self, username: str) -> User | None:
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                f"SELECT {_USER_COLS} FROM users WHERE username = ?", (username,)
            )
            row = await cur.fetchone()
        return _row_to_user(row) if row else None

    async def get_user_by_oidc_subject(self, subject: str) -> User | None:
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                f"SELECT {_USER_COLS} FROM users WHERE oidc_subject = ?", (subject,)
            )
            row = await cur.fetchone()
        return _row_to_user(row) if row else None

    async def list_users(self) -> list[User]:
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(f"SELECT {_USER_COLS} FROM users ORDER BY username")
            rows = await cur.fetchall()
        return [_row_to_user(r) for r in rows]

    async def user_count(self) -> int:
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute("SELECT COUNT(*) FROM users")
            (n,) = await cur.fetchone()
        return int(n)

    async def delete_user(self, user_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            # FK cascades are not enabled on these connections; clear dependents explicitly.
            await conn.execute("DELETE FROM api_tokens WHERE user_id = ?", (user_id,))
            await conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            await conn.commit()

    async def set_password(self, user_id: int, password: str) -> None:
        ph = hash_password(password)
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (ph, user_id))
            await conn.commit()

    async def set_role(self, user_id: int, role: str) -> None:
        if role not in ("admin", "user"):
            raise ValueError(f"invalid role: {role}")
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
            await conn.commit()

    async def set_disabled(self, user_id: int, disabled: bool) -> None:
        ts = time.time() if disabled else None
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("UPDATE users SET disabled_at = ? WHERE id = ?", (ts, user_id))
            await conn.commit()

    async def create_session(self, user_id: int, *, ttl_seconds: int) -> str:
        sid = secrets.token_urlsafe(32)
        now = time.time()
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(
                "INSERT INTO sessions (id, user_id, created_at, expires_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (sid, user_id, now, now + ttl_seconds, now),
            )
            await conn.commit()
        return sid

    async def resolve_session(self, session_id: str) -> User | None:
        now = time.time()
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                f"SELECT u.{', u.'.join(_USER_COLS.split(', '))} "
                "FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.id = ? AND s.expires_at > ? AND u.disabled_at IS NULL",
                (session_id, now),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE id = ?", (now, session_id)
            )
            await conn.commit()
        return _row_to_user(row)

    async def delete_session(self, session_id: str) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            await conn.commit()

    async def purge_expired_sessions(self) -> int:
        now = time.time()
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            await conn.commit()
        return cur.rowcount

    # --- Personal API tokens ---

    async def create_api_token(
        self, user_id: int, *, name: str, expires_at: float | None = None
    ) -> tuple[ApiToken, str]:
        """Create a token for ``user_id``. Returns (metadata, plaintext).

        The plaintext is not stored and cannot be recovered later.
        """
        plaintext = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
        now = time.time()
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                "INSERT INTO api_tokens (user_id, name, token_hash, prefix, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    name,
                    hash_api_token(plaintext),
                    plaintext[:_TOKEN_DISPLAY_LEN],
                    now,
                    expires_at,
                ),
            )
            await conn.commit()
            tid = cur.lastrowid
            cur = await conn.execute(f"SELECT {_TOKEN_COLS} FROM api_tokens WHERE id = ?", (tid,))
            row = await cur.fetchone()
        return _row_to_token(row), plaintext

    async def list_api_tokens(self, user_id: int) -> list[ApiToken]:
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                f"SELECT {_TOKEN_COLS} FROM api_tokens WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,),
            )
            rows = await cur.fetchall()
        return [_row_to_token(r) for r in rows]

    async def delete_api_token(self, user_id: int, token_id: int) -> bool:
        """Revoke one of ``user_id``'s tokens. Returns False if no such token."""
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                "DELETE FROM api_tokens WHERE id = ? AND user_id = ?", (token_id, user_id)
            )
            await conn.commit()
        return cur.rowcount > 0

    async def resolve_api_token(self, token: str) -> User | None:
        """Return the owning user for a valid, unexpired token of an enabled user."""
        if not token.startswith(API_TOKEN_PREFIX):
            return None
        now = time.time()
        th = hash_api_token(token)
        async with aiosqlite.connect(self.db_path) as conn:
            cur = await conn.execute(
                f"SELECT t.id, u.{', u.'.join(_USER_COLS.split(', '))} "
                "FROM api_tokens t JOIN users u ON u.id = t.user_id "
                "WHERE t.token_hash = ? AND (t.expires_at IS NULL OR t.expires_at > ?) "
                "AND u.disabled_at IS NULL",
                (th, now),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            await conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row[0]))
            await conn.commit()
        return _row_to_user(row[1:])
