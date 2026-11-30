"""Personal API tokens: store, router, and Bearer auth in current_user/require_admin."""

from __future__ import annotations

import asyncio
import sqlite3
import time

from app.auth.store import AuthStore


def _store(c) -> AuthStore:
    return c.app.state.auth_store


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_token(c, name: str = "ci", **body) -> dict:
    r = c.post("/api/auth/tokens", json={"name": name, **body})
    assert r.status_code == 201, r.text
    return r.json()


def test_create_returns_plaintext_once_and_list_hides_it(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    created = _create_token(c, "my-script")
    assert created["token"].startswith("lgp_")
    assert created["prefix"] == created["token"][: len(created["prefix"])]
    assert created["expires_at"] is None
    assert created["last_used_at"] is None

    listed = c.get("/api/auth/tokens").json()
    assert len(listed) == 1
    assert listed[0]["id"] == created["id"]
    assert listed[0]["name"] == "my-script"
    assert "token" not in listed[0]


def test_plaintext_not_stored(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    token = _create_token(c)["token"]
    conn = sqlite3.connect(_store(c).db_path)
    rows = conn.execute("SELECT * FROM api_tokens").fetchall()
    conn.close()
    assert rows
    for row in rows:
        assert token not in [str(v) for v in row]


def test_valid_bearer_token_authenticates(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    token = _create_token(c)["token"]
    c.cookies.clear()

    assert c.get("/api/auth/me").status_code == 401
    r = c.get("/api/auth/me", headers=_bearer(token))
    assert r.status_code == 200
    assert r.json() == {"username": "alice", "role": "user"}

    listed = c.get("/api/auth/tokens", headers=_bearer(token)).json()
    assert listed[0]["last_used_at"] is not None


def test_cookie_auth_still_works(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    _create_token(c)
    r = c.get("/api/auth/me")
    assert r.status_code == 200
    assert r.json()["username"] == "alice"


def test_invalid_bearer_is_401_even_with_valid_cookie(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    r = c.get("/api/auth/me", headers=_bearer("lgp_not-a-real-token"))
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert c.get("/api/auth/me", headers=_bearer("")).status_code == 401


def test_revoked_token_rejected(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    created = _create_token(c)
    assert c.get("/api/auth/me", headers=_bearer(created["token"])).status_code == 200

    assert c.delete(f"/api/auth/tokens/{created['id']}").status_code == 204
    assert c.get("/api/auth/me", headers=_bearer(created["token"])).status_code == 401
    assert c.get("/api/auth/tokens").json() == []
    assert c.delete(f"/api/auth/tokens/{created['id']}").status_code == 404


def test_expired_token_rejected(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    store = _store(c)
    user = _run(store.get_user_by_username("alice"))
    _meta, token = _run(store.create_api_token(user.id, name="old", expires_at=time.time() - 1))
    assert c.get("/api/auth/me", headers=_bearer(token)).status_code == 401


def test_expires_in_days_sets_expiry(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    before = time.time()
    created = _create_token(c, expires_in_days=30)
    assert before + 30 * 86400 - 5 < created["expires_at"] < time.time() + 30 * 86400 + 5
    assert c.get("/api/auth/me", headers=_bearer(created["token"])).status_code == 200


def test_disabled_user_token_rejected(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    token = _create_token(c)["token"]
    store = _store(c)
    user = _run(store.get_user_by_username("alice"))
    _run(store.set_disabled(user.id, True))
    assert c.get("/api/auth/me", headers=_bearer(token)).status_code == 401
    _run(store.set_disabled(user.id, False))
    assert c.get("/api/auth/me", headers=_bearer(token)).status_code == 200


def test_deleted_user_tokens_removed(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    token = _create_token(c)["token"]
    store = _store(c)
    user = _run(store.get_user_by_username("alice"))
    _run(store.delete_user(user.id))
    assert _run(store.list_api_tokens(user.id)) == []
    assert c.get("/api/auth/me", headers=_bearer(token)).status_code == 401


def test_token_inherits_role(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")  # role=user
    user_token = _create_token(c)["token"]
    c.cookies.clear()
    c.login("root", role="admin")
    admin_token = _create_token(c)["token"]
    c.cookies.clear()

    assert c.get("/api/users", headers=_bearer(user_token)).status_code == 403
    assert c.get("/api/users", headers=_bearer(admin_token)).status_code == 200


def test_token_cannot_mint_tokens(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    token = _create_token(c)["token"]
    c.cookies.clear()
    r = c.post("/api/auth/tokens", json={"name": "x"}, headers=_bearer(token))
    assert r.status_code == 403
    # ...but can list and revoke its owner's tokens
    listed = c.get("/api/auth/tokens", headers=_bearer(token)).json()
    assert len(listed) == 1


def test_cannot_revoke_another_users_token(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    alice_tok = _create_token(c)
    c.cookies.clear()
    c.login("bob")
    assert c.delete(f"/api/auth/tokens/{alice_tok['id']}").status_code == 404
    assert c.get("/api/auth/me", headers=_bearer(alice_tok["token"])).status_code == 200
    assert c.get("/api/auth/tokens").json() == []


def test_token_endpoints_require_auth(authed_lifespan_client):
    c = authed_lifespan_client
    assert c.get("/api/auth/tokens").status_code == 401
    assert c.post("/api/auth/tokens", json={"name": "x"}).status_code == 401
    assert c.delete("/api/auth/tokens/1").status_code == 401


def test_create_token_validation(authed_lifespan_client):
    c = authed_lifespan_client
    c.login("alice")
    assert c.post("/api/auth/tokens", json={"name": ""}).status_code == 422
    r = c.post("/api/auth/tokens", json={"name": "x", "expires_in_days": 0})
    assert r.status_code == 422
