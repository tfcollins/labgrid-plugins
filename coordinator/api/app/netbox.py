"""Read-only NetBox lookup for the place detail page.

A place is matched to the NetBox device of the same name: ``adi-lg netbox
add-hardware`` registers each board under its place name. Only an exact,
unique name match counts - a near miss would show another board's rack,
outlet and console as this place's.

Failures never raise into the API: an unreachable NetBox, a rejected token or
an unreadable CA bundle is logged and reported in ``error`` - or, when there is
one, the last good answer is served instead.
"""

from __future__ import annotations

import asyncio
import logging
import re
import ssl
import time
from typing import Any

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# NetBox 4.5+ accepts "Bearer nbt_<key>.<token>" for v2 tokens and
# "Token <token>" for v1 ones - the same scheme pynetbox uses for add-hardware.
_HEADER_PREFIX = re.compile(r"^(?:authorization:\s*)?(?:bearer|token)(?:\s+|$)", re.IGNORECASE)


# REST root of the netbox-dut plugin (boards, proposals, the host agents' reports).
DUT_API = "/api/plugins/dut"


def auth_header(raw_token: str) -> str:
    """The Authorization header value for a token as pasted (prefix and quotes dropped)."""
    token = _HEADER_PREFIX.sub("", raw_token.strip().strip("\"'").strip())
    return f"Bearer {token}" if token.startswith("nbt_") else f"Token {token}"


class NetBoxPowerConnection(BaseModel):
    port_name: str
    connected_device: str | None = None
    connected_outlet: str | None = None


class NetBoxConsoleConnection(BaseModel):
    port_name: str
    connected_device: str | None = None
    connected_port: str | None = None


class NetBoxDeviceInfo(BaseModel):
    id: int
    name: str
    display: str | None = None
    url: str
    status: str | None = None
    site: str | None = None
    location: str | None = None
    rack: str | None = None
    rack_url: str | None = None
    position: float | None = None
    face: str | None = None
    device_type: str | None = None
    manufacturer: str | None = None
    role: str | None = None
    primary_ip: str | None = None
    comments: str | None = None
    power_connections: list[NetBoxPowerConnection] = Field(default_factory=list)
    console_connections: list[NetBoxConsoleConnection] = Field(default_factory=list)


class PlaceNetBoxResponse(BaseModel):
    configured: bool = True
    matched: bool = False
    device: NetBoxDeviceInfo | None = None
    # Set when NetBox couldn't be asked (unreachable, token rejected, ...), so
    # "not matched" isn't mistaken for "this board isn't in NetBox".
    error: str | None = None


def _name(obj: Any) -> str | None:
    return obj.get("name") if isinstance(obj, dict) else None


def _choice(obj: Any) -> str | None:
    """A NetBox choice field: ``{"value": ..., "label": ...}``, or a bare value."""
    if isinstance(obj, dict):
        return obj.get("value")
    return str(obj) if obj else None


def _peer(port: dict) -> tuple[str | None, str | None]:
    """(device, port) at the far end of the cable on ``port``, if it is cabled."""
    peers = port.get("link_peers") or []
    if not peers or not isinstance(peers[0], dict):
        return None, None
    return _name(peers[0].get("device")), peers[0].get("name")


class NetBoxReadError(RuntimeError):
    """A NetBox read this client gave up on; the message is safe to show."""


def _describe(e: Exception) -> str:
    """A short, secret-free reason a lookup failed, for the place page."""
    if isinstance(e, NetBoxReadError):
        return str(e)
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code in (401, 403):
            return f"NetBox rejected the API token (HTTP {code})"
        return f"NetBox returned HTTP {code}"
    if isinstance(e, httpx.TimeoutException):
        return "NetBox did not answer in time"
    if isinstance(e, httpx.TransportError):
        return f"cannot reach NetBox: {e}"
    return f"NetBox lookup failed: {type(e).__name__}"


# httpx puts the request URL into its messages; callers show this instead.
describe_failure = _describe


class NetBoxClient:
    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        public_url: str | None = None,
        ttl_seconds: int = 60,
        verify: bool = True,
        ca_bundle: str | None = None,
    ):
        self.url = url.rstrip("/") if url else None
        self.token = token
        self.public_url = public_url.rstrip("/") if public_url else self.url
        self.ttl_seconds = ttl_seconds
        self._setup_error: str | None = None
        self.verify: bool | ssl.SSLContext = verify
        if verify and ca_bundle:
            try:
                self.verify = ssl.create_default_context(cafile=ca_bundle)
            except (OSError, ssl.SSLError) as e:
                # Reported on every lookup rather than stopping the API from starting.
                self._setup_error = f"cannot load NetBox CA bundle {ca_bundle}: {e}"
                logger.error("%s", self._setup_error)
        self._cache: dict[str, tuple[float, PlaceNetBoxResponse]] = {}
        self._client: httpx.AsyncClient | None = None
        self._dut_cache: dict[tuple[str, str], tuple[float, list[dict] | None]] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.token)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.url,
                headers={"Authorization": auth_header(self.token), "Accept": "application/json"},
                timeout=5.0,
                verify=self.verify,
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def get_place_info(self, place_name: str) -> PlaceNetBoxResponse:
        if not self.is_configured:
            return PlaceNetBoxResponse(configured=False, matched=False, device=None)
        if self._setup_error:
            return PlaceNetBoxResponse(configured=True, error=self._setup_error)

        now = time.monotonic()
        cached = self._cache.get(place_name)
        if cached and now - cached[0] < self.ttl_seconds:
            return cached[1]

        try:
            res = await self._fetch_device(place_name)
        except Exception as e:
            logger.warning("NetBox lookup failed for place '%s': %s", place_name, e)
            if cached:
                return cached[1]
            return PlaceNetBoxResponse(configured=True, error=_describe(e))
        self._cache[place_name] = (now, res)
        return res

    async def get_board(self, name: str) -> dict | None:
        """The DUT plugin's board record for the device called *name*, uncached.

        None when NetBox has no such board or does not have the plugin. Raises
        when NetBox cannot be asked, so a caller that must know whether a board
        is managed can refuse instead of guessing.
        """
        if self._setup_error:
            raise RuntimeError(self._setup_error)
        resp = await self._get_client().get(DUT_API + "/boards/", params={"device": name})
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return results[0] if results else None

    # --- DUT plugin lists: what the host agents (adi-lg agent) posted ---

    PAGE_SIZE = 200
    MAX_ROWS = 2000

    async def _dut_list(self, path: str, params: dict[str, str]) -> list[dict] | None:
        """Every row of one DUT plugin list, read-only. None when the plugin is not there.

        Raises when NetBox cannot answer or refuses the token, so the caller can
        say "could not ask" instead of "nothing found". A good answer is kept
        for the usual TTL.
        """
        if self._setup_error:
            raise NetBoxReadError(self._setup_error)
        key = (path, repr(sorted(params.items())))
        cached = self._dut_cache.get(key)
        now = time.monotonic()
        if cached and now - cached[0] < self.ttl_seconds:
            return cached[1]
        rows: list[dict] | None = []
        while True:
            resp = await self._get_client().get(
                DUT_API + path,
                params={**params, "limit": str(self.PAGE_SIZE), "offset": str(len(rows))},
            )
            if resp.status_code == 404 and not rows:
                rows = None  # no such plugin; a 404 on a later page is a failure
                break
            resp.raise_for_status()
            body = resp.json()
            page = body.get("results", [])
            rows.extend(page)
            if not page or len(rows) >= body.get("count", 0):
                break
            if len(rows) >= self.MAX_ROWS:
                # A cut list would make everything past the cut look missing.
                raise NetBoxReadError(
                    f"NetBox has more than {self.MAX_ROWS} rows in {path.strip('/')}; "
                    "the list was not read"
                )
        self._dut_cache[key] = (now, rows)
        return rows

    def _link(self, path: str) -> str:
        return f"{self.public_url}{path}"

    async def list_boards(self) -> list[dict] | None:
        """The DUT plugin's boards: lifecycle state, whether managed, and the last apply."""
        rows = await self._dut_list("/boards/", {})
        if rows is None:
            return None
        return [
            {
                "name": _name(b.get("device")),
                "state": b.get("state"),
                "managed": bool(b.get("managed")),
                "setup": (b.get("setup") or {}).get("slug"),
                "exporter_host": _name(b.get("exporter_host")),
                "apply_status": b.get("apply_status"),
                "apply_message": b.get("apply_message") or None,
                # Set when an apply succeeds; a pending or failed status leaves it alone.
                "last_successful_apply": b.get("applied_at"),
                "link": self._link(f"/plugins/dut/boards/{b.get('id')}/"),
            }
            for b in rows
        ]

    async def list_proposals(self, status: str = "open") -> list[dict] | None:
        """Changes the host agents proposed to NetBox, in one status. Resolved in NetBox."""
        rows = await self._dut_list("/proposals/", {"status": status})
        if rows is None:
            return None
        return [
            {
                "board": p.get("board_name"),
                "host": p.get("host") or None,
                "kind": p.get("kind") or None,
                "summary": p.get("summary") or None,
                "found": p.get("found"),
                "netbox": p.get("netbox"),
                "applicable": bool(p.get("applicable")),
                "status": p.get("status"),
                "created": p.get("created"),
                "link": self._link(f"/plugins/dut/proposals/{p.get('id')}/"),
            }
            for p in rows
        ]

    async def _fetch_device(self, place_name: str) -> PlaceNetBoxResponse:
        client = self._get_client()
        resp = await client.get("/api/dcim/devices/", params={"name": place_name})
        resp.raise_for_status()
        results = resp.json().get("results", [])

        if len(results) != 1:
            if results:
                logger.warning(
                    "NetBox has %d devices named '%s' (one per site?); not picking one",
                    len(results),
                    place_name,
                )
            return PlaceNetBoxResponse(configured=True, matched=False, device=None)

        raw = results[0]
        dev_id = raw["id"]
        base = self.public_url
        rack = raw.get("rack") if isinstance(raw.get("rack"), dict) else None
        dtype = raw.get("device_type") if isinstance(raw.get("device_type"), dict) else {}
        ip = raw.get("primary_ip")

        power, console = await self._fetch_connections(client, dev_id)

        return PlaceNetBoxResponse(
            configured=True,
            matched=True,
            device=NetBoxDeviceInfo(
                id=dev_id,
                name=raw.get("name") or place_name,
                display=raw.get("display"),
                url=f"{base}/dcim/devices/{dev_id}/",
                status=_choice(raw.get("status")),
                site=_name(raw.get("site")),
                location=_name(raw.get("location")),
                rack=_name(rack),
                rack_url=f"{base}/dcim/racks/{rack['id']}/" if rack and rack.get("id") else None,
                position=raw.get("position"),
                face=_choice(raw.get("face")),
                device_type=dtype.get("model"),
                manufacturer=_name(dtype.get("manufacturer")),
                role=_name(raw.get("role")),
                primary_ip=ip.get("address") if isinstance(ip, dict) else None,
                comments=raw.get("comments") or None,
                power_connections=power,
                console_connections=console,
            ),
        )

    async def _fetch_connections(
        self, client: httpx.AsyncClient, device_id: int
    ) -> tuple[list[NetBoxPowerConnection], list[NetBoxConsoleConnection]]:
        """The device's power and console ports and what each is cabled to.

        Best effort: a failure here still shows the device, just without its cabling.
        """
        power_resp, console_resp = await asyncio.gather(
            client.get("/api/dcim/power-ports/", params={"device_id": device_id}),
            client.get("/api/dcim/console-ports/", params={"device_id": device_id}),
            return_exceptions=True,
        )

        def ports(resp, endpoint: str) -> list[dict]:
            if isinstance(resp, httpx.Response) and resp.status_code == 200:
                return resp.json().get("results", [])
            logger.warning("NetBox %s for device %s failed: %s", endpoint, device_id, resp)
            return []

        power = []
        for port in ports(power_resp, "power-ports"):
            dev, outlet = _peer(port)
            power.append(
                NetBoxPowerConnection(
                    port_name=port.get("name", "Power"),
                    connected_device=dev,
                    connected_outlet=outlet,
                )
            )
        console = []
        for port in ports(console_resp, "console-ports"):
            dev, peer_port = _peer(port)
            console.append(
                NetBoxConsoleConnection(
                    port_name=port.get("name", "Console"),
                    connected_device=dev,
                    connected_port=peer_port,
                )
            )
        return power, console
