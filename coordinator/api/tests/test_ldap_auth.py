from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from ldap3.core.exceptions import LDAPInvalidCredentialsResult

from app.auth import ldap
from app.config import Settings


@pytest.mark.parametrize("scheme", ["ldap", "ldaps"])
def test_search_and_bind_over_tls(monkeypatch, scheme):
    search = Mock(
        response=[],
        entries=[SimpleNamespace(entry_dn="uid=alice,ou=Users,dc=example,dc=org")],
    )
    user = Mock()
    connect = Mock(side_effect=[search, user])
    monkeypatch.setattr(ldap, "Connection", connect)
    settings = Settings(
        ldap_url=f"{scheme}://directory.example.org",
        ldap_base_dn="ou=Users,dc=example,dc=org",
    )
    assert ldap.verify_ldap_password(settings, "a*(b)", "pw")
    search.search.assert_called_once()
    assert search.search.call_args.args[1] == r"(uid=a\2a\28b\29)"
    assert connect.call_args_list[-1].kwargs["user"] == search.entries[0].entry_dn
    for connection in (search, user):
        tls = [call.start_tls()] if scheme == "ldap" else []
        assert connection.mock_calls[: len(tls) + 2] == [call.open(), *tls, call.bind()]
        connection.unbind.assert_called_once()


def test_invalid_user_bind_does_not_authenticate(monkeypatch):
    search = Mock(response=[], entries=[SimpleNamespace(entry_dn="uid=alice,dc=example")])
    user = Mock()
    user.bind.side_effect = LDAPInvalidCredentialsResult()
    monkeypatch.setattr(ldap, "Connection", Mock(side_effect=[search, user]))
    cfg = Settings(ldap_url="ldaps://directory.example", ldap_base_dn="dc=example")
    assert not ldap.verify_ldap_password(cfg, "alice", "wrong")
    user.unbind.assert_called_once()


def test_failed_starttls_never_sends_password(monkeypatch):
    search = Mock()
    search.start_tls.return_value = False
    monkeypatch.setattr(ldap, "Connection", Mock(return_value=search))
    cfg = Settings(ldap_url="ldap://directory.example", ldap_base_dn="dc=example")
    with pytest.raises(ldap.LDAPUnavailable):
        ldap.verify_ldap_password(cfg, "alice", "pw")
    search.bind.assert_not_called()
    search.unbind.assert_called_once()


def test_plaintext_ldap_skips_starttls_only_when_allowed(monkeypatch):
    search = Mock(response=[], entries=[SimpleNamespace(entry_dn="uid=alice,dc=example")])
    user = Mock()
    monkeypatch.setattr(ldap, "Connection", Mock(side_effect=[search, user]))
    cfg = Settings(
        ldap_url="ldap://directory.example",
        ldap_base_dn="dc=example",
        ldap_allow_plaintext=True,
    )
    assert ldap.verify_ldap_password(cfg, "alice", "pw")
    search.start_tls.assert_not_called()
    user.start_tls.assert_not_called()
    user.bind.assert_called_once()
