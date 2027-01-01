"""Unit tests for the coordinator REST write helpers (login/create_place/
add_match/set_place_tags) added to adi_lg_plugins.hw_ci.coordinator.

Mocked the same way tests/test_discover_places.py mocks the read path:
monkeypatch `urllib.request.urlopen` with a fake that inspects the
`Request` object and returns a canned response.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from adi_lg_plugins.hw_ci import coordinator as coord_mod


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_login_returns_session_cookie(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["body"] = json.loads(req.data)
        resp = _Resp(b'{"username": "admin", "role": "admin"}')
        resp.headers = {"Set-Cookie": "lg_session=abc123; Path=/; HttpOnly"}
        return resp

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    cookie = coord_mod.login("coord:8000", "admin", "hunter2")

    assert captured["url"] == "http://coord:8000/api/auth/login"
    assert captured["method"] == "POST"
    assert captured["body"] == {"username": "admin", "password": "hunter2"}
    assert cookie == "lg_session=abc123"


def test_login_raises_without_cookie(monkeypatch):
    def fake_urlopen(req, timeout=None):
        resp = _Resp(b"{}")
        resp.headers = {}
        return resp

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="no session cookie"):
        coord_mod.login("coord:8000", "admin", "hunter2")


def test_login_raises_on_bad_credentials(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"invalid credentials")
        )

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="401"):
        coord_mod.login("coord:8000", "admin", "wrong")


def test_login_401_says_which_credentials_to_use(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="(?s)LG_API_USERNAME.*OIDC"):
        coord_mod.login("coord:8000", "admin", "wrong")


def test_login_refused_on_default_port_points_at_lg_api(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    monkeypatch.delenv("LG_API", raising=False)
    monkeypatch.delenv("ADI_LG_API", raising=False)
    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="(?s)cannot reach .*Connection refused.*LG_API"):
        coord_mod.login("coord:8000", "admin", "x")


def test_login_untrusted_certificate_points_at_ssl_cert_file(monkeypatch):
    import ssl

    def fake_urlopen(req, timeout=None):
        raise urllib.error.URLError(ssl.SSLCertVerificationError("self-signed certificate"))

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="SSL_CERT_FILE"):
        coord_mod.login("https://coord", "admin", "x")


def test_create_place_posts_name_with_cookie(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["body"] = json.loads(req.data)
        captured["cookie"] = req.headers.get("Cookie")
        return _Resp(b'{"name": "rack1"}')

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    coord_mod.create_place("coord:8000", "lg_session=abc123", "rack1")

    assert captured["url"] == "http://coord:8000/api/places"
    assert captured["method"] == "POST"
    assert captured["body"] == {"name": "rack1"}
    assert captured["cookie"] == "lg_session=abc123"


def test_create_place_swallows_already_exists(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 400, "Bad Request", {}, io.BytesIO(b"place 'rack1' already exists")
        )

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    coord_mod.create_place("coord:8000", "lg_session=abc123", "rack1")  # must not raise


def test_create_place_reraises_other_errors(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"not authenticated")
        )

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="401"):
        coord_mod.create_place("coord:8000", "lg_session=abc123", "rack1")


def test_add_match_posts_pattern(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data)
        return _Resp(b"{}")

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    coord_mod.add_match("coord:8000", "lg_session=abc123", "rack1", "host/GROUP/*")

    assert captured["url"] == "http://coord:8000/api/places/rack1/matches"
    assert captured["body"] == {"pattern": "host/GROUP/*", "rename": None}


def test_set_place_tags_puts_tags(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["body"] = json.loads(req.data)
        return _Resp(b"{}")

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    coord_mod.set_place_tags("coord:8000", "lg_session=abc123", "rack1", {"carrier": "zcu102"})

    assert captured["url"] == "http://coord:8000/api/places/rack1/tags"
    assert captured["method"] == "PUT"
    assert captured["body"] == {"tags": {"carrier": "zcu102"}}


def test_get_place_returns_the_place(monkeypatch):
    captured = {}

    def fake_urlopen(url, timeout=None):
        captured["url"] = url
        return _Resp(b'{"name": "rack1", "matches": [], "tags": {}}')

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)

    assert coord_mod.get_place("coord:8000", "rack1")["name"] == "rack1"
    assert captured["url"] == "http://coord:8000/api/places/rack1"


def test_get_place_returns_none_for_an_unknown_place(monkeypatch):
    def fake_urlopen(url, timeout=None):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"not found"))

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)

    assert coord_mod.get_place("coord:8000", "rack1") is None


def test_get_place_reports_other_errors(monkeypatch):
    def fake_urlopen(url, timeout=None):
        raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, io.BytesIO(b"no coordinator"))

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(RuntimeError, match="502 no coordinator"):
        coord_mod.get_place("coord:8000", "rack1")


@pytest.mark.parametrize(
    ("match", "pattern"),
    [
        (
            {"exporter": "rack1", "group": "ZCU102_AD9081", "cls": "*", "name": None},
            "rack1/ZCU102_AD9081/*",
        ),
        (
            {"exporter": "*", "group": "g", "cls": "SerialPort", "name": "uart"},
            "*/g/SerialPort/uart",
        ),
    ],
)
def test_match_pattern_is_the_pattern_the_match_was_added_with(match, pattern):
    assert coord_mod.match_pattern(match) == pattern


# --- acquire / release / delete a match (agent apply) ----------------------------------------


def _capture(captured, body=b"{}"):
    def fake_urlopen(req, timeout=None):
        captured.append(
            {
                "url": req.full_url,
                "method": req.get_method(),
                "body": json.loads(req.data) if req.data else None,
                "cookie": req.headers.get("Cookie"),
            }
        )
        return _Resp(body)

    return fake_urlopen


def test_acquire_place_posts_with_cookie_and_returns_true(monkeypatch):
    captured = []
    monkeypatch.setattr(
        coord_mod.urllib.request, "urlopen", _capture(captured, b'{"acquired": "rack1"}')
    )
    assert coord_mod.acquire_place("coord:8000", "lg_session=abc123", "rack1") is True
    assert captured[0]["url"] == "http://coord:8000/api/places/rack1/acquire"
    assert captured[0]["method"] == "POST"
    assert captured[0]["cookie"] == "lg_session=abc123"


def test_acquire_place_held_by_someone_else_is_false(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 409, "Conflict", {}, io.BytesIO(b"place rack1 already acquired")
        )

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    assert coord_mod.acquire_place("coord:8000", "lg_session=abc123", "rack1") is False


def test_acquire_place_other_errors_raise(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"labgrid acquire failed")
        )

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="502"):
        coord_mod.acquire_place("coord:8000", "lg_session=abc123", "rack1")


def test_release_place_posts_without_force(monkeypatch):
    captured = []
    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", _capture(captured))
    coord_mod.release_place("coord:8000", "lg_session=abc123", "rack1")
    assert captured[0]["url"] == "http://coord:8000/api/places/rack1/release"
    assert captured[0]["method"] == "POST"
    assert captured[0]["cookie"] == "lg_session=abc123"


def test_release_place_not_owner_raises(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"not owner"))

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="403"):
        coord_mod.release_place("coord:8000", "lg_session=abc123", "rack1")


def test_delete_match_sends_pattern_and_rename(monkeypatch):
    captured = []
    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", _capture(captured))
    coord_mod.delete_match("coord:8000", "lg_session=abc123", "rack1", "host/GROUP/*")
    coord_mod.delete_match("coord:8000", "lg_session=abc123", "rack1", "h/g/Cls", rename="x")
    assert captured[0]["url"] == "http://coord:8000/api/places/rack1/matches"
    assert captured[0]["method"] == "DELETE"
    assert captured[0]["body"] == {"pattern": "host/GROUP/*", "rename": None}
    assert captured[1]["body"] == {"pattern": "h/g/Cls", "rename": "x"}
    assert captured[0]["cookie"] == "lg_session=abc123"


def test_place_names_are_quoted_in_urls(monkeypatch):
    captured = []

    def fake_urlopen(req, timeout=None):
        captured.append(req if isinstance(req, str) else req.full_url)
        return _Resp(b"{}")

    monkeypatch.setattr(coord_mod.urllib.request, "urlopen", fake_urlopen)
    name = "a b/../*?#x"
    coord_mod.get_place("coord:8000", name)
    coord_mod.acquire_place("coord:8000", "c", name)
    coord_mod.release_place("coord:8000", "c", name)
    coord_mod.add_match("coord:8000", "c", name, "e/g/*")
    coord_mod.delete_match("coord:8000", "c", name, "e/g/*")
    coord_mod.set_place_tags("coord:8000", "c", name, {"k": "v"})
    quoted = "a%20b%2F..%2F%2A%3F%23x"
    assert captured == [
        f"http://coord:8000/api/places/{quoted}",
        f"http://coord:8000/api/places/{quoted}/acquire",
        f"http://coord:8000/api/places/{quoted}/release",
        f"http://coord:8000/api/places/{quoted}/matches",
        f"http://coord:8000/api/places/{quoted}/matches",
        f"http://coord:8000/api/places/{quoted}/tags",
    ]
