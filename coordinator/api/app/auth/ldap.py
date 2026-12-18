"""Authenticate explicitly enrolled dashboard users against an LDAP directory."""

from __future__ import annotations

import re
import ssl
from urllib.parse import urlsplit

from ldap3 import NO_ATTRIBUTES, NONE, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import (
    LDAPException,
    LDAPInvalidCredentialsResult,
    LDAPSizeLimitExceededResult,
)
from ldap3.utils.conv import escape_filter_chars

from ..config import Settings

_TIMEOUT = 5


class LDAPUnavailable(Exception):
    """The directory could not be queried or its configuration was invalid."""


def verify_ldap_password(settings: Settings, username: str, password: str) -> bool:
    # Some directories accept a bind with an empty password as anonymous.
    if not password:
        return False

    try:
        url = urlsplit(settings.ldap_url or "")
        attribute = settings.ldap_user_attribute
        bind_password = settings.ldap_bind_password
        if (
            url.scheme not in {"ldap", "ldaps"}
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or not settings.ldap_base_dn
            or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]*", attribute)
            or bool(settings.ldap_bind_dn)
            != bool(bind_password and bind_password.get_secret_value())
        ):
            raise LDAPUnavailable

        use_ssl = url.scheme == "ldaps"
        server = Server(
            url.hostname,
            port=url.port or (636 if use_ssl else 389),
            use_ssl=use_ssl,
            tls=Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=settings.ldap_ca_bundle),
            get_info=NONE,
            connect_timeout=_TIMEOUT,
        )

        def connect(dn: str | None, secret: str | None) -> Connection:
            return Connection(
                server,
                user=dn,
                password=secret,
                auto_bind="NONE",
                auto_referrals=False,
                receive_timeout=_TIMEOUT,
                raise_exceptions=True,
            )

        def bind(connection: Connection) -> None:
            connection.open()
            if not use_ssl and not settings.ldap_allow_plaintext and not connection.start_tls():
                raise LDAPUnavailable
            if not connection.bind():
                raise LDAPUnavailable

        search = connect(
            settings.ldap_bind_dn, bind_password.get_secret_value() if bind_password else None
        )
        try:
            bind(search)
            try:
                search.search(
                    settings.ldap_base_dn,
                    f"({attribute}={escape_filter_chars(username)})",
                    search_scope=SUBTREE,
                    attributes=NO_ATTRIBUTES,
                    size_limit=2,
                    time_limit=_TIMEOUT,
                )
            except LDAPSizeLimitExceededResult:
                return False
            # Referrals can make uniqueness unknowable, even when one entry matched.
            if any(item["type"] == "searchResRef" for item in search.response):
                return False
            entries = search.entries
            if len(entries) != 1:
                return False
            dn = entries[0].entry_dn
        finally:
            search.unbind()

        user = connect(dn, password)
        try:
            bind(user)
            return True
        except LDAPInvalidCredentialsResult:
            return False
        finally:
            user.unbind()
    except (LDAPException, OSError, ValueError) as exc:
        raise LDAPUnavailable from exc
