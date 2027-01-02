"""The agent's read-only tools: what the model is shown, and that they never raise."""

from __future__ import annotations

import json
import time

import aiosqlite
import pytest
import pytest_asyncio

from app.agent import tools as agent_tools
from app.agent.context import AgentContext
from app.agent.store import AgentStore
from app.agent.tools import TOOLS, call_tool, tool_specs
from app.board_health.store import BoardHealthStore
from app.catalog import BoardCatalog
from app.models import PlaceModel, ReservationModel, ResourceMatchModel, ResourceModel
from app.netbox import NetBoxClient
from app.places.hold_limits import PlaceHoldLimitStore
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder


class FakeClient:
    connected = True

    def __init__(self):
        self.places = {
            "tron": PlaceModel(
                name="tron",
                tags={"boot-strategy": "BootZynqMPJTAG"},
                acquired="ci/runner",
                acquired_at=1000.0,
                matches=[
                    ResourceMatchModel(exporter="tron", group="board", cls="*"),
                    ResourceMatchModel(exporter="dead-host", group="board", cls="*"),
                ],
            ),
            "spare": PlaceModel(name="spare"),
        }
        self.resources = [
            ResourceModel(
                exporter="tron",
                group="board",
                cls="NetworkPowerPort",
                name="power",
                params={"host": "10.0.0.5", "password": "hunter2", "api_token": "abc"},
                avail=True,
            ),
            ResourceModel(
                exporter="tron", group="board", cls="NetworkSerialPort", name="serial", avail=False
            ),
        ]

    def get_places(self):
        return list(self.places.values())

    def get_place(self, name):
        return self.places.get(name)

    def get_resources(self, exporter_filter=None, cls_filter=None, avail_filter=None):
        out = self.resources
        if exporter_filter:
            out = [r for r in out if r.exporter == exporter_filter]
        return out

    async def get_reservations(self):
        return [ReservationModel(owner="ci/runner", token="TOK", state="waiting", created=5.0)]


@pytest_asyncio.fixture
async def ctx(tmp_path):
    db = str(tmp_path / "h.db")
    recorder = Recorder(db)
    await recorder.start()
    health = BoardHealthStore(db)
    await health.initialize()
    agent_store = AgentStore(db)
    await agent_store.initialize()
    context = AgentContext(
        client=FakeClient(),
        recorder=recorder,
        place_store=PlaceAcquisitionStore(db),
        hold_limits=PlaceHoldLimitStore(db, fallback_default_seconds=28800),
        health_store=health,
        agent_store=agent_store,
        netbox=NetBoxClient(url=None, token=None),
        catalog=BoardCatalog.model_validate(
            {"boards": {"ad9081": {"image": "2023_R2_P1", "carriers": {"zcu102": {}}}}}
        ),
    )
    yield context
    await recorder.stop()


async def _call(ctx, name, args=None):
    return json.loads(await call_tool(ctx, name, args or {}))


@pytest.mark.asyncio
async def test_list_places_shows_how_many_resources_each_match_selects(ctx):
    places = {p["name"]: p for p in (await _call(ctx, "list_places"))["places"]}
    tron = places["tron"]
    assert tron["acquired"] == "ci/runner"
    assert tron["acquired_at"] == 1000.0
    assert tron["tags"] == {"boot-strategy": "BootZynqMPJTAG"}
    by_pattern = {m["pattern"]: m["resources"] for m in tron["matches"]}
    assert by_pattern == {"tron/board/*": 2, "dead-host/board/*": 0}
    assert places["spare"]["matches"] == []


@pytest.mark.asyncio
async def test_get_place_lists_the_matched_resources_and_unknown_place_is_an_error(ctx):
    place = await _call(ctx, "get_place", {"name": "tron"})
    assert {r["name"] for r in place["resources"]} == {"power", "serial"}
    missing = await _call(ctx, "get_place", {"name": "nope"})
    assert "no place" in missing["error"]


@pytest.mark.asyncio
async def test_secret_looking_resource_parameters_are_not_shown_to_the_model(ctx):
    text = await call_tool(ctx, "list_resources", {})
    assert "hunter2" not in text
    assert "abc" not in json.loads(text)["resources"][0]["params"].values()
    params = json.loads(text)["resources"][0]["params"]
    assert params["host"] == "10.0.0.5"
    assert params["password"] == "<redacted>"


def test_credentials_inside_urls_and_nested_parameters_are_redacted():
    from app.agent.tools import _redact

    cleaned = _redact(
        {
            "host": "http://admin:hunter2@10.0.0.5/outlet",
            "extra": {"proxy": "exp1", "auth": {"password": "hunter2", "user": "admin"}},
            "urls": ["rfc2217://root:hunter2@exp1:4000", "plain"],
            "port": 4,
            "community": "private-string",
            "psk": "abc123",
        }
    )
    assert cleaned["community"] == cleaned["psk"] == "<redacted>"
    assert "hunter2" not in json.dumps(cleaned)
    assert cleaned["host"] == "http://<redacted>@10.0.0.5/outlet"
    assert cleaned["extra"]["proxy"] == "exp1"
    assert cleaned["extra"]["auth"] == {"password": "<redacted>", "user": "admin"}
    assert cleaned["urls"] == ["rfc2217://<redacted>@exp1:4000", "plain"]
    assert cleaned["port"] == 4


@pytest.mark.asyncio
async def test_list_exporters_counts_resources_and_availability(ctx):
    answer = await _call(ctx, "list_exporters")
    assert answer["exporters"] == [
        {"name": "tron", "resources": 2, "available": 1, "groups": ["board"]}
    ]
    assert answer["not_connected_but_seen_before"] == []


@pytest.mark.asyncio
async def test_an_exporter_that_went_offline_is_told_apart_from_one_never_seen(ctx):
    now = time.time()
    async with aiosqlite.connect(ctx.recorder.db_path) as conn:
        await conn.executemany(
            "INSERT INTO resource_availability (resource_key, available, changed_at) VALUES (?,?,?)",
            [
                ("bq/board/NetworkService/NetworkService", 1, now - 9000),
                ("bq/board/NetworkService/NetworkService", 0, now - 600),
                ("tron/board/NetworkPowerPort/power", 1, now - 50),
            ],
        )
        await conn.commit()
    answer = await _call(ctx, "list_exporters")
    assert [e["name"] for e in answer["exporters"]] == ["tron"]
    # bq exported resources until ten minutes ago: offline, not a typo in a match.
    [gone] = answer["not_connected_but_seen_before"]
    assert gone["name"] == "bq"
    assert abs(gone["last_seen"] - (now - 600)) < 1


@pytest.mark.asyncio
async def test_list_reservations(ctx):
    reservations = (await _call(ctx, "list_reservations"))["reservations"]
    assert reservations[0]["token"] == "TOK"
    assert reservations[0]["state"] == "waiting"


@pytest.mark.asyncio
async def test_dashboard_settings_shows_what_refers_to_places(ctx):
    await ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    await ctx.place_store.claim("gone", 7)
    schedule = await ctx.health_store.create_schedule(
        name="nightly", cron_expression="0 2 * * *", places=["tron", "gone"]
    )
    settings = await _call(ctx, "dashboard_settings")
    assert settings["known_places"] == ["spare", "tron"]
    assert settings["hold_limit_overrides"] == {"gone": 3600}
    assert settings["acquisition_records"][0]["place"] == "gone"
    assert settings["health_schedules"][0]["id"] == schedule.id
    assert settings["health_schedules"][0]["places"] == ["tron", "gone"]


@pytest.mark.asyncio
async def test_recent_events_are_limited_to_the_window(ctx):
    now = time.time()
    async with aiosqlite.connect(ctx.recorder.db_path) as conn:
        await conn.executemany(
            "INSERT INTO events (timestamp, event_type, place_name) VALUES (?, ?, ?)",
            [(now - 3 * 86400, "old", "tron"), (now - 60, "place_acquired", "tron")],
        )
        await conn.commit()
    events = (await _call(ctx, "recent_events", {"hours": 24}))["events"]
    assert [e["event_type"] for e in events] == ["place_acquired"]


@pytest.mark.asyncio
async def test_health_summary_gives_the_latest_run_per_place(ctx):
    run = await ctx.health_store.create_run(place_name="tron", trigger="manual")
    summary = await _call(ctx, "health_summary")
    assert summary["latest_run_per_place"]["tron"]["id"] == run.id
    assert summary["recent_runs"][0]["place"] == "tron"
    # Boot logs are long and not needed to judge a schedule.
    assert "log_output" not in summary["recent_runs"][0]


@pytest.mark.asyncio
async def test_board_catalog_and_unconfigured_netbox(ctx):
    catalog = await _call(ctx, "board_catalog")
    assert catalog["boards"]["ad9081"]["carriers"] == ["zcu102"]
    assert (await _call(ctx, "netbox_place_info", {"place": "tron"}))["configured"] is False


@pytest.mark.asyncio
async def test_unknown_tool_bad_arguments_and_a_crash_all_come_back_as_errors(ctx, monkeypatch):
    assert "unknown tool" in (await _call(ctx, "rm_rf"))["error"]
    assert "name" in (await _call(ctx, "get_place", {}))["error"]

    async def boom(_ctx, _args):
        raise RuntimeError("db is locked")

    monkeypatch.setitem(
        TOOLS,
        "list_places",
        TOOLS["list_places"].__class__(
            name="list_places", description="", parameters={}, handler=boom
        ),
    )
    assert "db is locked" in (await _call(ctx, "list_places"))["error"]


@pytest.mark.asyncio
async def test_long_output_is_cut_with_a_note(ctx, monkeypatch):
    monkeypatch.setattr(agent_tools, "MAX_TOOL_OUTPUT", 200)
    ctx.client.places = {f"p{i}": PlaceModel(name=f"p{i}") for i in range(100)}
    text = await call_tool(ctx, "list_places", {})
    assert len(text) < 400
    assert "truncated" in text


def test_tool_specs_are_openai_function_definitions():
    specs = tool_specs(["list_places", "get_place", "report_finding", "propose_fix"])
    assert [s["function"]["name"] for s in specs] == [
        "list_places",
        "get_place",
        "report_finding",
        "propose_fix",
    ]
    for spec in specs:
        assert spec["type"] == "function"
        assert spec["function"]["description"]
        assert spec["function"]["parameters"]["type"] == "object"
    with pytest.raises(KeyError):
        tool_specs(["nope"])


@pytest.mark.asyncio
async def test_calling_every_tool_leaves_the_lab_and_the_database_as_they_were(ctx):
    import sqlite3

    await ctx.hold_limits.set_override("spare", 3600, updated_by="ann")
    await ctx.place_store.claim("spare", 7)

    def snapshot():
        db = sqlite3.connect(ctx.recorder.db_path)
        try:
            dump = list(db.iterdump())
        finally:
            db.close()
        lab = (
            {n: p.model_dump() for n, p in ctx.client.places.items()},
            [r.model_dump() for r in ctx.client.resources],
        )
        return dump, lab

    before = snapshot()
    # The fake coordinator has no method that changes anything, so a tool that
    # tried one would answer with an error instead of data.
    for name in TOOLS:
        answer = await _call(ctx, name, {"place": "tron", "name": "tron"})
        assert not answer.get("error"), (name, answer)
    assert snapshot() == before


def test_no_tool_can_change_the_lab():
    # The registry is the whole surface the model has; none of it may mutate.
    mutating = ("delete", "release", "acquire", "set_", "cancel", "add_", "prune", "remove")
    for name in TOOLS:
        assert not name.startswith(mutating), name


# --- NetBox reports ---


class FakeNetBox:
    is_configured = True

    def __init__(self, boards=None, proposals=None):
        self.boards, self.proposals, self.asked = boards, proposals, []

    async def list_boards(self):
        if isinstance(self.boards, Exception):
            raise self.boards
        return self.boards

    async def list_proposals(self, status):
        self.asked.append(status)
        return self.proposals


def _nb_board(name, **kw):
    return {
        "name": name,
        "state": "active",
        "managed": True,
        "apply_status": "in_sync",
        "apply_message": None,
        "link": f"https://netbox.example/plugins/dut/boards/{name}/",
        **kw,
    }


@pytest.mark.asyncio
async def test_netbox_boards_adds_whether_each_board_has_a_place(ctx):
    ctx.netbox = FakeNetBox(boards=[_nb_board("tron"), _nb_board("ghost", apply_status="failed")])
    answer = await _call(ctx, "netbox_boards")
    assert answer["configured"] is True
    by_name = {b["name"]: b for b in answer["boards"]}
    assert by_name["tron"]["has_place"] is True
    assert by_name["ghost"]["has_place"] is False
    # "spare" is a place NetBox has no board for.
    assert answer["places_without_a_board"] == ["spare"]


@pytest.mark.asyncio
async def test_netbox_boards_puts_the_short_facts_and_the_troubled_boards_first(ctx):
    boards = [_nb_board(f"ok-{i:03d}", apply_message="x" * 150) for i in range(70)]
    boards.append(_nb_board("zz-broken", apply_status="failed"))
    boards.append(_nb_board("zz-waiting", apply_status="pending"))
    ctx.netbox = FakeNetBox(boards=boards)
    text = await call_tool(ctx, "netbox_boards", {})
    answer = json.loads(text)  # a cut-off answer would not parse
    assert answer["total"] == 72 and answer["returned"] == len(answer["boards"]) < 72
    assert answer["counts"] == {"failed": 1, "pending": 1, "in_sync": 70}
    assert answer["places_without_a_board"] == ["spare", "tron"]
    assert [b["name"] for b in answer["boards"][:2]] == ["zz-broken", "zz-waiting"]
    # The key order is part of the contract: what must not be lost comes before the rows.
    assert list(answer).index("places_without_a_board") < list(answer).index("boards")

    seen, offset = [], 0
    while offset is not None:
        page = await _call(ctx, "netbox_boards", {"offset": offset})
        seen += [b["name"] for b in page["boards"]]
        offset = page["next_offset"]
    assert sorted(seen) == sorted(b["name"] for b in boards)


@pytest.mark.asyncio
async def test_netbox_boards_does_not_compare_with_places_it_cannot_see(ctx):
    ctx.netbox = FakeNetBox(boards=[_nb_board("tron")])
    ctx.client.connected = False
    answer = await _call(ctx, "netbox_boards")
    assert "not connected" in answer["error"] and "boards" not in answer


@pytest.mark.asyncio
async def test_netbox_proposals_default_to_the_open_ones(ctx):
    ctx.netbox = FakeNetBox(proposals=[{"board": "tron", "status": "open"}])
    answer = await _call(ctx, "netbox_proposals")
    assert answer["proposals"] == [{"board": "tron", "status": "open"}]
    assert ctx.netbox.asked == ["open"]
    await _call(ctx, "netbox_proposals", {"status": "stale"})
    assert ctx.netbox.asked == ["open", "stale"]
    assert "error" in await _call(ctx, "netbox_proposals", {"status": "everything"})


@pytest.mark.asyncio
async def test_netbox_proposals_come_in_pages_with_long_values_shortened(ctx):
    ctx.netbox = FakeNetBox(
        proposals=[
            {
                "board": f"b{i}",
                "summary": "s",
                "found": {"blob": "y" * 5000, "password": "hunter2"},
                "netbox": {"k": "v"},
            }
            for i in range(45)
        ]
    )
    text = await call_tool(ctx, "netbox_proposals", {})
    first = json.loads(text)
    assert "hunter2" not in text
    assert first["total"] == 45 and first["next_offset"] == first["returned"] < 45
    assert len(json.dumps(first["proposals"][0]["found"])) < 900
    assert first["proposals"][0]["netbox"] == {"k": "v"}
    rest = await _call(ctx, "netbox_proposals", {"offset": first["next_offset"]})
    assert rest["proposals"][0]["board"] == f"b{first['returned']}"


@pytest.mark.asyncio
async def test_netbox_tools_say_plainly_what_is_missing(ctx):
    import httpx

    assert await _call(ctx, "netbox_boards") == {"configured": False}
    assert await _call(ctx, "netbox_proposals") == {"configured": False}
    ctx.netbox = FakeNetBox(boards=None, proposals=None)
    assert (await _call(ctx, "netbox_boards"))["plugin_installed"] is False
    assert (await _call(ctx, "netbox_proposals"))["plugin_installed"] is False
    request = httpx.Request("GET", "http://netbox.internal:8000/api/plugins/dut/boards/")
    ctx.netbox = FakeNetBox(
        boards=httpx.HTTPStatusError(
            "Client error '403 Forbidden' for url 'http://netbox.internal:8000/api/x'",
            request=request,
            response=httpx.Response(403, request=request),
        )
    )
    answer = await _call(ctx, "netbox_boards")
    assert answer["error"] == "NetBox rejected the API token (HTTP 403)"


# --- A NetBox answer is never cut: pages are filled by size ---


def _real_board(i, message_len=200, name_len=64):
    # Every field list_boards returns, at the plugin's field limits.
    name = f"board-{i:04d}-".ljust(name_len, "n")
    return {
        "name": name,
        "state": "active",
        "managed": True,
        "setup": "zcu102-ad9081-fmc-evaluation-setup",
        "exporter_host": "exporter-host-".ljust(64, "h"),
        "apply_status": "failed",
        "apply_message": "m" * message_len,
        "last_successful_apply": "2027-01-01T05:00:00.123456Z",
        "link": f"https://netbox.example.internal.lan/plugins/dut/boards/{i}/",
    }


def _real_proposal(i, big=False):
    return {
        "board": f"zcu102-ad9081-{i:03d}" if not big else "b" * 200,
        "host": "exporter-host-1" if not big else "h" * 200,
        "kind": "adopt",
        "summary": "Adopt the Kuiper boot files found on the host" if not big else "s" * 500,
        "found": {
            "kuiper_release": "2023_R2_P1",
            "kuiper_bootbin": "zynqmp-zcu102-rev10-ad9081/m8_l4/BOOT.BIN",
            "kuiper_devicetree": "zynqmp-zcu102-rev10-ad9081/m8_l4/system.dtb",
            "kuiper_kernel": "zynqmp-common/Image",
            "note": 'é "quoted" ' * (40 if big else 1),
        },
        "netbox": {"kuiper_release": "", "kuiper_bootbin": "", "kuiper_devicetree": ""},
        "applicable": True,
        "status": "open",
        "created": "2027-01-01T04:00:00.123456Z",
        "link": f"https://netbox.example.internal.lan/plugins/dut/proposals/{i}/",
    }


async def _every_page(ctx, tool, key, args=None):
    """Walk the pages; every answer must be whole JSON under the cap."""
    from app.agent.tools import MAX_TOOL_OUTPUT

    rows, offset, calls = [], 0, 0
    while offset is not None:
        text = await call_tool(ctx, tool, {**(args or {}), "offset": offset})
        assert len(text) <= MAX_TOOL_OUTPUT and "truncated" not in text
        page = json.loads(text)
        assert page["returned"] == len(page[key]) >= 1
        rows += page[key]
        offset, calls = page["next_offset"], calls + 1
        assert calls < 200
    return rows


@pytest.mark.parametrize("big", [False, True])
@pytest.mark.asyncio
async def test_every_open_proposal_is_readable_however_long_the_rows_are(ctx, big):
    proposals = [_real_proposal(i, big) for i in range(60)]
    ctx.netbox = FakeNetBox(proposals=proposals)
    rows = await _every_page(ctx, "netbox_proposals", "proposals")
    assert [r["link"] for r in rows] == [p["link"] for p in proposals]
    assert rows[0]["found"]["kuiper_release"] == "2023_R2_P1"


@pytest.mark.asyncio
async def test_every_board_is_readable_with_the_longest_messages_and_names(ctx):
    boards = [_real_board(i) for i in range(60)]
    ctx.netbox = FakeNetBox(boards=boards)
    rows = await _every_page(ctx, "netbox_boards", "boards")
    assert sorted(r["name"] for r in rows) == sorted(b["name"] for b in boards)


@pytest.mark.asyncio
async def test_many_places_without_a_board_do_not_crowd_out_the_boards(ctx):
    from app.models import PlaceModel

    for i in range(700):
        name = f"place-{i:04d}-".ljust(64, "p")
        ctx.client.places[name] = PlaceModel(name=name)
    ctx.netbox = FakeNetBox(boards=[_real_board(i) for i in range(30)])
    first = await _call(ctx, "netbox_boards")
    assert first["places_without_a_board_total"] == 702
    assert 1 <= len(first["places_without_a_board"]) < 702
    assert first["returned"] >= 10
    rows = await _every_page(ctx, "netbox_boards", "boards")
    assert len(rows) == 30


@pytest.mark.asyncio
async def test_an_offset_sent_as_text_or_as_a_float_is_understood(ctx):
    ctx.netbox = FakeNetBox(proposals=[_real_proposal(i) for i in range(5)])
    for offset in ("2", 2.0, 2):
        page = await _call(ctx, "netbox_proposals", {"offset": offset})
        assert page["offset"] == 2 and page["returned"] == 3 and page["next_offset"] is None
    past = await _call(ctx, "netbox_proposals", {"offset": 50})
    assert past["returned"] == 0 and past["total"] == 5 and past["next_offset"] is None
    for bad in (-1, 2.5, "two", True):
        assert "offset" in (await _call(ctx, "netbox_proposals", {"offset": bad}))["error"]


def test_a_shortened_value_is_not_json_inside_json():
    from app.agent.tools import _short

    value = {"note": 'é "quoted" ' * 200, "keep": "v", "password": "hunter2"}
    short = _short(value)
    text = json.dumps(short, ensure_ascii=False)
    assert short["keep"] == "v" and short["password"] == "<redacted>"
    assert len(text) < 500 and "\\\\" not in text
    assert _short({"k": "v"}) == {"k": "v"}
    huge = {f"key{i}": {f"n{j}": "x" * 500 for j in range(50)} for i in range(50)}
    assert len(json.dumps(_short(huge))) < 900


@pytest.mark.asyncio
async def test_one_enormous_row_is_shortened_not_cut(ctx):
    monster = {**_real_proposal(0), "summary": "s" * 20000, "board": "b" * 5000}
    ctx.netbox = FakeNetBox(proposals=[monster, _real_proposal(1)])
    rows = await _every_page(ctx, "netbox_proposals", "proposals")
    assert len(rows) == 2 and rows[0]["summary"].startswith("sss")
    assert len(rows[0]["summary"]) < 300 and rows[0]["link"] == monster["link"]
