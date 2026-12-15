"""NetBox client for the agent: the dut plugin's API, over urllib (no extra dependencies)."""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

from adi_lg_plugins.tools.netbox.client import clean_token

API = "/api/plugins/dut"


class NetBoxUnavailable(Exception):
    """NetBox could not be reached, timed out or answered 5xx."""


class NetBoxError(Exception):
    """NetBox refused a request (4xx other than a missing spec)."""

    def __init__(self, status: int, message: str = ""):
        self.status = status
        super().__init__(f"NetBox answered {status}" + (f": {message}" if message else ""))


class NetBoxAgentClient:
    def __init__(self, url: str, token: str, *, verify: bool | str = True, timeout: float = 30.0):
        self.base = url.rstrip("/")
        token = clean_token(token)
        self._auth = f"Bearer {token}" if token.startswith("nbt_") else f"Token {token}"
        self.timeout = timeout
        self._context = None
        if verify is False:
            self._context = ssl._create_unverified_context()  # noqa: S323 - asked for by the caller
        elif isinstance(verify, str):
            self._context = ssl.create_default_context(cafile=verify)

    def _request(self, url: str, body: dict | None = None) -> dict | list:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(  # noqa: S310
            url,
            data=data,
            method="POST" if body is not None else "GET",
            headers={
                "Authorization": self._auth,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._context) as r:  # noqa: S310
                raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code >= 500:
                raise NetBoxUnavailable(f"NetBox answered {e.code}") from e
            detail = e.read().decode(errors="replace")[:200] if hasattr(e, "read") else ""
            raise NetBoxError(e.code, detail) from e
        except (OSError, ValueError) as e:  # URLError, timeouts, refused, bad JSON
            reason = getattr(e, "reason", e)
            raise NetBoxUnavailable(f"cannot reach NetBox: {reason}") from e
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            if body is not None:  # a 2xx POST with a non-JSON body still went through
                return {}
            raise NetBoxUnavailable("NetBox sent a response that is not JSON") from None

    def _next_url(self, link: str) -> str:
        """The next page on *our* NetBox: only the link's path and query are used.

        NetBox behind a proxy may write its own scheme/host into ``next``; the token must
        only ever go to ``self.base``. When the link's path already holds the base path
        (NetBox's BASE_PATH), it is not added twice.
        """
        nxt, base = urllib.parse.urlsplit(link), urllib.parse.urlsplit(self.base)
        prefix = base.path.rstrip("/")
        path = nxt.path if not prefix or nxt.path.startswith(prefix + "/") else prefix + nxt.path
        return urllib.parse.urlunsplit((base.scheme, base.netloc, path, nxt.query, ""))

    def _all(self, url: str) -> list[dict]:
        out: list[dict] = []
        seen: set[str] = set()
        while url:
            if url in seen:
                raise NetBoxError(0, "pagination loops back to a page already read")
            seen.add(url)
            page = self._request(url)
            out += page["results"]
            link = page.get("next")
            url = self._next_url(link) if link else None
        return out

    def spec(self, name: str) -> dict | None:
        try:
            return self._request(f"{self.base}{API}/specs/{urllib.parse.quote(name, safe='')}/")
        except NetBoxError as e:
            if e.status == 404:
                return None
            raise

    def setups(self) -> list[dict]:
        return self._all(f"{self.base}{API}/setups/")

    def boards_for_host(self, host_device: str) -> list[str]:
        query = urllib.parse.urlencode({"exporter_host": host_device})
        rows = self._all(f"{self.base}{API}/boards/?{query}")
        return [r["device"]["name"] for r in rows]

    def report(self, payload: dict) -> dict:
        return self._request(f"{self.base}{API}/agent/report/", payload)
