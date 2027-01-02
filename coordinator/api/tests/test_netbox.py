import httpx
import pytest
import respx

from app.netbox import NetBoxClient, PlaceNetBoxResponse, auth_header


@pytest.mark.asyncio
async def test_netbox_client_unconfigured():
    client = NetBoxClient(url=None, token=None)
    assert not client.is_configured
    resp = await client.get_place_info("tron")
    assert resp.configured is False
    assert resp.matched is False
    assert resp.device is None


@pytest.mark.asyncio
@respx.mock
async def test_netbox_client_device_matched():
    client = NetBoxClient(
        url="http://netbox.mock",
        token="testtoken123",
        public_url="https://netbox.public.mock",
        ttl_seconds=10,
    )
    assert client.is_configured

    device_payload = {
        "count": 1,
        "results": [
            {
                "id": 42,
                "name": "tron",
                "display": "tron",
                "status": {"value": "active", "label": "Active"},
                "site": {"id": 1, "name": "US-Home", "slug": "us-home"},
                "location": {"id": 1, "name": "Lab Bench", "slug": "lab-bench"},
                "rack": {"id": 10, "name": "Bench-Rack-1"},
                "position": 12.0,
                "face": {"value": "front", "label": "Front"},
                "device_type": {
                    "id": 5,
                    "model": "ADRV9009-ZU11EG",
                    "manufacturer": {"name": "Analog Devices"},
                },
                "role": {"name": "DUT"},
                "primary_ip": {"address": "10.0.1.243/24"},
                "comments": "Connected to ADRV2CRR-FMC",
            }
        ],
    }

    power_payload = {
        "count": 1,
        "results": [
            {
                "name": "Power 1",
                "link_peers": [
                    {
                        "device": {"name": "pdu-homeassistant"},
                        "name": "Outlet 1",
                    }
                ],
            }
        ],
    }

    console_payload = {
        "count": 1,
        "results": [
            {
                "name": "Console",
                "link_peers": [
                    {
                        "device": {"name": "tron-exporter"},
                        "name": "ttyUSB0",
                    }
                ],
            }
        ],
    }

    respx.get("http://netbox.mock/api/dcim/devices/?name=tron").respond(
        status_code=200, json=device_payload
    )
    respx.get("http://netbox.mock/api/dcim/power-ports/?device_id=42").respond(
        status_code=200, json=power_payload
    )
    respx.get("http://netbox.mock/api/dcim/console-ports/?device_id=42").respond(
        status_code=200, json=console_payload
    )

    res = await client.get_place_info("tron")
    assert res.configured is True
    assert res.matched is True
    assert res.device is not None
    assert res.device.id == 42
    assert res.device.name == "tron"
    assert res.device.url == "https://netbox.public.mock/dcim/devices/42/"
    assert res.device.rack == "Bench-Rack-1"
    assert res.device.rack_url == "https://netbox.public.mock/dcim/racks/10/"
    assert res.device.position == 12.0
    assert res.device.site == "US-Home"
    assert res.device.location == "Lab Bench"
    assert res.device.device_type == "ADRV9009-ZU11EG"
    assert res.device.manufacturer == "Analog Devices"
    assert res.device.primary_ip == "10.0.1.243/24"
    assert len(res.device.power_connections) == 1
    assert res.device.power_connections[0].connected_device == "pdu-homeassistant"
    assert res.device.power_connections[0].connected_outlet == "Outlet 1"
    assert len(res.device.console_connections) == 1
    assert res.device.console_connections[0].connected_device == "tron-exporter"
    assert res.device.console_connections[0].connected_port == "ttyUSB0"

    # Cached call: check that a second request returns cached response
    res2 = await client.get_place_info("tron")
    assert res2.device.id == 42
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_netbox_client_not_found():
    client = NetBoxClient(url="http://netbox.mock", token="testtoken123")
    respx.get("http://netbox.mock/api/dcim/devices/?name=unknown").respond(
        status_code=200, json={"count": 0, "results": []}
    )

    res = await client.get_place_info("unknown")
    assert res.configured is True
    assert res.matched is False
    assert res.device is None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_netbox_client_network_error_graceful():
    client = NetBoxClient(url="http://netbox.mock", token="testtoken123")
    respx.get("http://netbox.mock/api/dcim/devices/?name=err").mock(
        side_effect=httpx.ConnectError("Connection refused")
    )

    res = await client.get_place_info("err")
    assert res.configured is True
    assert res.matched is False
    assert res.error.startswith("cannot reach NetBox")
    assert res.device is None
    await client.close()


def test_get_place_netbox_endpoint_not_found(client):
    resp = client.get("/api/places/nonexistent/netbox")
    assert resp.status_code == 404


def test_get_place_netbox_endpoint_unconfigured(client_with_data):
    resp = client_with_data.get("/api/places/vcu118-lab1/netbox")
    assert resp.status_code == 200
    data = resp.json()
    assert data["configured"] is False
    assert data["matched"] is False
    assert data["device"] is None


def test_get_place_netbox_endpoint_returns_the_lookup(client_with_data):
    from app.main import app

    seen = []

    class StubNetBox:
        async def get_place_info(self, name):
            seen.append(name)
            return PlaceNetBoxResponse(configured=True, matched=False)

    app.state.netbox = StubNetBox()
    try:
        resp = client_with_data.get("/api/places/vcu118-lab1/netbox")
    finally:
        del app.state.netbox
    assert resp.status_code == 200
    assert resp.json() == {"configured": True, "matched": False, "device": None, "error": None}
    assert seen == ["vcu118-lab1"]


@pytest.mark.parametrize(
    ("raw", "header"),
    [
        ("0123456789abcdef", "Token 0123456789abcdef"),
        ("nbt_abc.secret", "Bearer nbt_abc.secret"),
        ("  Bearer nbt_abc.secret ", "Bearer nbt_abc.secret"),
        ('"Token 0123"', "Token 0123"),
    ],
)
def test_the_token_is_sent_the_way_netbox_expects(raw, header):
    assert auth_header(raw) == header


@pytest.mark.asyncio
@respx.mock
async def test_the_token_goes_in_the_authorization_header():
    client = NetBoxClient(url="http://netbox.mock", token="nbt_abc.secret")
    route = respx.get("http://netbox.mock/api/dcim/devices/?name=tron").respond(
        status_code=200, json={"count": 0, "results": []}
    )

    await client.get_place_info("tron")

    assert route.calls.last.request.headers["Authorization"] == "Bearer nbt_abc.secret"
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_a_name_shared_by_several_devices_is_not_matched():
    # Device names are unique per site, so two sites can both have a "tron".
    client = NetBoxClient(url="http://netbox.mock", token="t")
    respx.get("http://netbox.mock/api/dcim/devices/?name=tron").respond(
        status_code=200,
        json={"count": 2, "results": [{"id": 1, "name": "tron"}, {"id": 2, "name": "tron"}]},
    )

    res = await client.get_place_info("tron")

    assert res.configured is True
    assert res.matched is False
    assert res.error is None  # NetBox answered; there's just no single match
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_a_rejected_token_is_not_matched_and_not_cached():
    client = NetBoxClient(url="http://netbox.mock", token="bad")
    route = respx.get("http://netbox.mock/api/dcim/devices/?name=tron").respond(
        status_code=403, json={"detail": "Invalid token"}
    )

    res = await client.get_place_info("tron")
    await client.get_place_info("tron")

    assert res.configured is True
    assert res.matched is False
    assert res.error == "NetBox rejected the API token (HTTP 403)"
    assert route.call_count == 2  # retried, not served from cache
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_the_last_answer_is_kept_while_netbox_is_down():
    client = NetBoxClient(url="http://netbox.mock", token="t", ttl_seconds=0)
    devices = respx.get("http://netbox.mock/api/dcim/devices/?name=tron")
    devices.respond(status_code=200, json={"count": 1, "results": [{"id": 7, "name": "tron"}]})
    respx.get("http://netbox.mock/api/dcim/power-ports/?device_id=7").respond(
        status_code=200, json={"results": []}
    )
    respx.get("http://netbox.mock/api/dcim/console-ports/?device_id=7").respond(
        status_code=200, json={"results": []}
    )
    assert (await client.get_place_info("tron")).matched is True

    devices.mock(side_effect=httpx.ConnectError("Connection refused"))
    res = await client.get_place_info("tron")

    assert res.matched is True
    assert res.device.id == 7
    assert res.error is None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_the_device_is_shown_when_its_cabling_cannot_be_read():
    client = NetBoxClient(url="http://netbox.mock", token="t")
    respx.get("http://netbox.mock/api/dcim/devices/?name=tron").respond(
        status_code=200, json={"count": 1, "results": [{"id": 7, "name": "tron"}]}
    )
    respx.get("http://netbox.mock/api/dcim/power-ports/?device_id=7").respond(status_code=500)
    respx.get("http://netbox.mock/api/dcim/console-ports/?device_id=7").mock(
        side_effect=httpx.ReadTimeout("slow")
    )

    res = await client.get_place_info("tron")

    assert res.matched is True
    assert res.device.url == "http://netbox.mock/dcim/devices/7/"
    assert res.device.power_connections == []
    assert res.device.console_connections == []
    await client.close()


@pytest.mark.asyncio
async def test_an_unreadable_ca_bundle_is_reported_not_raised(tmp_path):
    client = NetBoxClient(
        url="http://netbox.mock", token="t", ca_bundle=str(tmp_path / "missing.pem")
    )

    res = await client.get_place_info("tron")

    assert res.configured is True
    assert res.matched is False
    assert "cannot load NetBox CA bundle" in res.error


@pytest.mark.asyncio
@respx.mock
async def test_get_board_returns_the_dut_plugin_record():
    route = respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(
        return_value=httpx.Response(
            200, json={"count": 1, "results": [{"id": 3, "managed": True, "state": "active"}]}
        )
    )
    client = NetBoxClient(url="http://netbox.mock", token="t")
    board = await client.get_board("tron")
    await client.close()
    assert board == {"id": 3, "managed": True, "state": "active"}
    assert route.calls[0].request.url.params["device"] == "tron"


@pytest.mark.asyncio
@respx.mock
async def test_get_board_is_none_without_a_record_or_without_the_plugin():
    client = NetBoxClient(url="http://netbox.mock", token="t")
    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(
        return_value=httpx.Response(200, json={"count": 0, "results": []})
    )
    assert await client.get_board("tron") is None
    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(
        return_value=httpx.Response(404, json={"detail": "Not found."})
    )
    assert await client.get_board("tron") is None
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_get_board_raises_when_netbox_cannot_answer():
    # The caller must be able to tell "not managed" from "could not ask".
    client = NetBoxClient(url="http://netbox.mock", token="t")
    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(return_value=httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_board("tron")
    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(
        side_effect=httpx.ConnectError("down")
    )
    with pytest.raises(httpx.ConnectError):
        await client.get_board("tron")
    await client.close()


# --- DUT plugin lists, read for the lab agent ---

_BOARD = {
    "id": 3,
    "url": "http://netbox.mock/api/plugins/dut/boards/3/",
    "display": "tron",
    "device": {"id": 11, "name": "tron", "url": "x"},
    "setup": {"id": 2, "name": "ZCU102 + AD9081", "slug": "zcu102-ad9081"},
    "exporter_host": {"id": 12, "name": "tron-host"},
    "state": "active",
    "extra_tags": {"secret-ish": "kept out"},
    "template_vars": {"a": 1},
    "managed": True,
    "apply_status": "failed",
    "apply_message": "exporter did not restart",
    "applied_hash": "abc",
    "applied_at": "2027-01-01T05:00:00Z",
    "custom_fields": {},
    "last_updated": "2027-01-01T05:00:01Z",
}
_PROPOSAL = {
    "id": 8,
    "board_name": "tron",
    "device": 11,
    "host": "tron-host",
    "kind": "tag",
    "fingerprint": "f00",
    "summary": "tag carrier differs",
    "found": {"carrier": "zcu102"},
    "netbox": {"carrier": "zc706"},
    "ops": [{"op": "set"}],
    "applicable": True,
    "status": "open",
    "created": "2027-01-01T04:00:00Z",
    "last_updated": "2027-01-01T04:00:00Z",
}


@pytest.mark.asyncio
@respx.mock
async def test_list_boards_keeps_what_matters_and_links_to_the_netbox_page():
    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(
        return_value=httpx.Response(200, json={"count": 1, "results": [_BOARD]})
    )
    client = NetBoxClient(url="http://netbox.mock", token="t", public_url="https://netbox.example")
    boards = await client.list_boards()
    await client.close()
    assert boards == [
        {
            "name": "tron",
            "state": "active",
            "managed": True,
            "setup": "zcu102-ad9081",
            "exporter_host": "tron-host",
            "apply_status": "failed",
            "apply_message": "exporter did not restart",
            # applied_at is the last apply that succeeded, not when the status was set.
            "last_successful_apply": "2027-01-01T05:00:00Z",
            "link": "https://netbox.example/plugins/dut/boards/3/",
        }
    ]


@pytest.mark.asyncio
@respx.mock
async def test_list_boards_reads_every_page_and_asks_again_only_after_the_ttl():
    def page(request):
        offset = int(request.url.params.get("offset", 0))
        rows = [{**_BOARD, "id": i, "device": {"name": f"b{i}"}} for i in range(offset, offset + 2)]
        return httpx.Response(200, json={"count": 5, "results": rows[: 5 - offset]})

    route = respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(side_effect=page)
    client = NetBoxClient(url="http://netbox.mock", token="t", ttl_seconds=60)
    client.PAGE_SIZE = 2
    boards = await client.list_boards()
    assert [b["name"] for b in boards] == ["b0", "b1", "b2", "b3", "b4"]
    assert route.call_count == 3
    await client.list_boards()
    assert route.call_count == 3
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_list_proposals_asks_for_one_status_and_drops_the_bulk():
    route = respx.get("http://netbox.mock/api/plugins/dut/proposals/").mock(
        return_value=httpx.Response(200, json={"count": 1, "results": [_PROPOSAL]})
    )
    client = NetBoxClient(url="http://netbox.mock", token="t")
    proposals = await client.list_proposals("open")
    await client.close()
    assert route.calls[0].request.url.params["status"] == "open"
    assert proposals == [
        {
            "board": "tron",
            "host": "tron-host",
            "kind": "tag",
            "summary": "tag carrier differs",
            "found": {"carrier": "zcu102"},
            "netbox": {"carrier": "zc706"},
            "applicable": True,
            "status": "open",
            "created": "2027-01-01T04:00:00Z",
            "link": "http://netbox.mock/plugins/dut/proposals/8/",
        }
    ]


@pytest.mark.asyncio
@respx.mock
async def test_dut_lists_say_when_the_plugin_is_missing_and_raise_when_netbox_fails():
    client = NetBoxClient(url="http://netbox.mock", token="t", ttl_seconds=0)
    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(
        return_value=httpx.Response(404, json={"detail": "Not found."})
    )
    assert await client.list_boards() is None
    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(return_value=httpx.Response(403))
    with pytest.raises(httpx.HTTPStatusError):
        await client.list_boards()
    respx.get("http://netbox.mock/api/plugins/dut/proposals/").mock(
        side_effect=httpx.ConnectError("down")
    )
    with pytest.raises(httpx.ConnectError):
        await client.list_proposals("open")
    await client.close()


@pytest.mark.asyncio
@respx.mock
async def test_a_dut_list_that_cannot_be_read_whole_is_an_error_not_a_short_list():
    from app.netbox import NetBoxReadError, describe_failure

    def page(request):
        offset = int(request.url.params.get("offset", 0))
        if offset >= 2:
            return httpx.Response(404, json={"detail": "Not found."})
        return httpx.Response(200, json={"count": 9, "results": [_BOARD, _BOARD]})

    respx.get("http://netbox.mock/api/plugins/dut/boards/").mock(side_effect=page)
    client = NetBoxClient(url="http://netbox.mock", token="t", ttl_seconds=60)
    # A 404 in the middle is a failure, not "the plugin is not installed".
    with pytest.raises(httpx.HTTPStatusError):
        await client.list_boards()

    respx.get("http://netbox.mock/api/plugins/dut/proposals/").mock(
        return_value=httpx.Response(200, json={"count": 9, "results": [_PROPOSAL, _PROPOSAL]})
    )
    client.MAX_ROWS = 4
    with pytest.raises(NetBoxReadError, match="more than 4"):
        await client.list_proposals("open")
    await client.close()

    assert describe_failure(NetBoxReadError("more than 4 rows")) == "more than 4 rows"


def test_a_netbox_failure_is_described_without_the_url_or_the_token():
    from app.netbox import describe_failure

    request = httpx.Request("GET", "http://netbox.internal:8000/api/plugins/dut/boards/?limit=200")
    forbidden = httpx.HTTPStatusError(
        "Client error '403 Forbidden' for url 'http://netbox.internal:8000/api/...'",
        request=request,
        response=httpx.Response(403, request=request),
    )
    assert describe_failure(forbidden) == "NetBox rejected the API token (HTTP 403)"
    assert describe_failure(httpx.ReadTimeout("")) == "NetBox did not answer in time"
    assert "internal" not in describe_failure(ValueError("http://netbox.internal:8000 broke"))
