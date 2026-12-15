import copy
import json
import logging
import os
import urllib.parse
from pathlib import Path

import pytest
from click.testing import CliRunner

from adi_lg_plugins.agent import cli as agent_cli
from adi_lg_plugins.agent import clients, cycle
from adi_lg_plugins.agent.clients import NetBoxError, NetBoxUnavailable
from adi_lg_plugins.tools.netbox.discover import HostHardware, SerialAdapter

HERE = Path(__file__).parent
ROOT = str(HERE / "fake_host")
CONFIGS = HERE.parents[1] / "exporter_configs"
SPEC = json.loads((HERE / "board_spec_v1.json").read_text())
GOLDEN = HERE / "agent_report_v1.json"
GOLDEN_V2 = HERE / "agent_report_v2.json"

# lablp-like: the exporter is lablp.local (EnvironmentFile), serving two places
PLACES = [
    {
        "name": "tlab",
        "tags": {},
        "matches": [{"exporter": "lablp.local", "group": "tlab", "cls": "*"}],
    },
    {"name": "vpk180", "tags": {}, "matches": [{"exporter": "lablp.local", "group": "vpk180"}]},
    {"name": "other", "tags": {}, "matches": [{"exporter": "elsewhere", "group": "x"}]},
]


class FakeNetBox:
    def __init__(self, specs=None, boards=(), fail_spec=(), down=False):
        self.specs = specs if specs is not None else {}
        self.boards = list(boards)
        self.fail_spec = set(fail_spec)
        self.unavailable_spec = set()  # these spec fetches answer 5xx
        self.down = down
        self.reports = []
        self.response = {"ok": True}

    def spec(self, name):
        if self.down:
            raise NetBoxUnavailable("netbox is down")
        if name in self.fail_spec:
            raise RuntimeError("boom with hunter2")
        if name in self.unavailable_spec:
            raise NetBoxUnavailable("NetBox answered 503")
        return copy.deepcopy(self.specs.get(name))

    def setups(self):
        if self.down:
            raise NetBoxUnavailable("netbox is down")
        return []

    def boards_for_host(self, host_device):
        if self.down:
            raise NetBoxUnavailable("netbox is down")
        return list(self.boards)

    def report(self, payload):
        if self.down:
            raise NetBoxUnavailable("netbox is down")
        self.reports.append(payload)
        return self.response


def _cfg():
    return cycle.AgentConfig(
        netbox_url="http://nb",
        netbox_token="t",
        coordinator="coord:20408",
        host="lablp",
        host_device="lablp",
        exporter_configs_dir=CONFIGS,
        root=ROOT,
    )


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("ADI_LG_API", raising=False)
    monkeypatch.delenv("LG_API", raising=False)
    nb = FakeNetBox(specs={"tlab": SPEC, "vpk180": SPEC})
    monkeypatch.setattr(cycle, "make_client", lambda cfg: nb)
    monkeypatch.setattr(cycle, "discover_local", lambda root="": HostHardware())
    monkeypatch.setattr(cycle.coordinator, "list_places", lambda api: copy.deepcopy(PLACES))
    monkeypatch.setattr(cycle.coordinator, "list_resources", lambda api: [])
    monkeypatch.setattr(cycle.coordinator, "get_catalog", lambda api: {"boards": {}})
    return nb


def _boards(report):
    return sorted({c["board"] for c in report["checks"]})


def test_run_once_builds_golden_shape(env):
    env.specs = {"tlab": SPEC}  # vpk180 has no NetBox device: a missing-device proposal
    report = cycle.run_once(_cfg())
    golden = json.loads(GOLDEN_V2.read_text())
    assert list(report) == list(golden)
    assert report["report_version"] == 2
    assert report["applies"] == []  # no board here is managed
    assert report["host"] == "lablp"
    assert set(report["hardware"]) == set(golden["hardware"])
    assert set(report["configs"][0]) == set(golden["configs"][0]) == {"path", "exporter", "groups"}
    assert set(report["checks"][0]) == set(golden["checks"][0])
    assert set(report["checks"][0]["items"][0]) == set(golden["checks"][0]["items"][0])
    assert report["proposals"]
    for p in report["proposals"]:
        assert set(p) == set(golden["proposals"][0])
    assert _boards(report) == ["tlab", "vpk180"]  # the place on another exporter is not ours
    assert "hunter2" not in json.dumps(report)
    assert env.reports == [report]


def test_run_once_coordinator_down(env, monkeypatch):
    def down(api):
        raise RuntimeError("connection refused")

    for name in ("list_places", "list_resources", "get_catalog"):
        monkeypatch.setattr(cycle.coordinator, name, down)
    env.boards = ["tlab"]
    result = cycle.run_cycle(_cfg())
    report = result.report
    assert _boards(report) == ["tlab"]
    assert sorted(c["level"] for c in report["checks"]) == [1, 2]
    for c in report["checks"]:
        assert c["status"] == "unknown"
        assert c["items"] == [
            {
                "kind": "coordinator",
                "item": "places",
                "status": "unknown",
                "message": "coordinator unreachable; records not compared",
            }
        ]
    # no proposals: NetBox keeps the open ones of a board whose checks are all unknown
    assert report["proposals"] == []
    assert report["hardware"] and report["configs"]
    assert env.reports == [report]
    assert result.errors and "coord:8000" in result.errors[0]

    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    out = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert out.exit_code == 2
    errors = [line for line in out.output.splitlines() if line.startswith("ERROR")]
    assert len(errors) == 1 and "coordinator unreachable" in errors[0]
    assert len(env.reports) == 2  # posted from the CLI too


def test_coordinator_reads_use_the_rest_base(env, monkeypatch):
    # C1: LG_COORDINATOR is the gRPC address; the REST helpers get host:8000
    seen = []
    for name, value in (("list_places", PLACES), ("list_resources", []), ("get_catalog", {})):
        monkeypatch.setattr(
            cycle.coordinator,
            name,
            lambda api, value=value: seen.append(api) or copy.deepcopy(value),
        )
    cycle.run_once(_cfg(), dry_run=True)
    assert seen == ["coord:8000"] * 3
    seen.clear()
    monkeypatch.setenv("ADI_LG_API", "http://api.lab:9000")
    cycle.run_once(_cfg(), dry_run=True)
    assert seen == ["http://api.lab:9000"] * 3


def test_no_place_matches_this_hosts_exporters(env, monkeypatch):
    # places read fine, configs name exporters, but nothing here is selected
    monkeypatch.setattr(cycle.coordinator, "list_places", lambda api: [copy.deepcopy(PLACES[2])])
    result = cycle.run_cycle(_cfg())
    assert result.report["checks"] == [] and env.reports == [result.report]
    assert result.errors and "no coordinator place" in result.errors[0]
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    out = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert out.exit_code == 2
    assert len([line for line in out.output.splitlines() if line.startswith("ERROR")]) == 1


def test_unreadable_environment_file_is_an_error(env, monkeypatch, caplog):
    # bq/nemo/nuc/lablp name their exporter only in /etc/default/labgrid-exporter; if the
    # agent's user can't read it, say so instead of quietly posting 0 boards
    real_open = open

    def guarded(path, *a, **k):
        if str(path).endswith("/etc/default/labgrid-exporter"):
            raise PermissionError(13, "denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", guarded)
    result = cycle.run_cycle(_cfg())
    assert result.report["checks"] == [] and env.reports == [result.report]
    assert any("/etc/default/labgrid-exporter is not readable" in e for e in result.errors)
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    out = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert out.exit_code == 2
    errors = [line for line in out.output.splitlines() if line.startswith("ERROR")]
    assert len(errors) == 1 and "/etc/default/labgrid-exporter" in errors[0]
    assert "envsecret42" not in out.output + caplog.text


def test_one_spec_fetch_5xx_makes_only_that_board_unknown(env):
    env.unavailable_spec = {"vpk180"}
    result = cycle.run_cycle(_cfg())
    bad = [c for c in result.report["checks"] if c["board"] == "vpk180"]
    assert [c["status"] for c in bad] == ["unknown", "unknown"]
    assert "NetBoxUnavailable" in bad[0]["items"][0]["message"]
    assert not [p for p in result.report["proposals"] if p["board"] == "vpk180"]
    assert [c for c in result.report["checks"] if c["board"] == "tlab"]
    assert env.reports == [result.report] and result.errors == []


def test_every_spec_fetch_5xx_is_fatal(env, monkeypatch):
    env.unavailable_spec = {"tlab", "vpk180"}
    with pytest.raises(NetBoxUnavailable):
        cycle.run_once(_cfg())
    assert env.reports == []
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    out = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert out.exit_code == 1


def test_render_crash_is_type_only(env, monkeypatch):
    # M5: any exception from the renderer, not only RenderError
    def crash(spec, hardware, configs_dir):
        raise KeyError("hunter2")

    monkeypatch.setattr(cycle, "render_spec", crash)
    report = cycle.run_once(_cfg(), dry_run=True)
    l1 = next(c for c in report["checks"] if c["board"] == "tlab" and c["level"] == 1)
    config = [i for i in l1["items"] if i["kind"] == "config"]
    assert config == [
        {
            "kind": "config",
            "item": "config",
            "status": "unknown",
            "message": "the board spec could not be rendered (KeyError)",
        }
    ]
    assert "hunter2" not in json.dumps(report)


def test_ingest_response_is_logged_and_summarised(env, monkeypatch, caplog):
    # I4: NetBox's answer (report.py ingest_report) is read, not dropped
    env.response = {
        "checks": 3,
        "skipped": 1,
        "proposals": {"created": 2, "updated": 0, "obsoleted": 1},
        "errors": ["proposals[0] (tlab/abc): bad op", "proposals[1] (tlab/def): bad op"],
    }
    # Other test modules quiet the "adi_lg_plugins" logger at import; pin this one's level.
    caplog.set_level(logging.WARNING, logger=cycle.log.name)
    result = cycle.run_cycle(_cfg())
    assert result.response == env.response
    warning = [r.getMessage() for r in caplog.records if "rejected part" in r.getMessage()]
    assert warning == [
        "NetBox rejected part of the report: 2 errors (first: proposals[0] (tlab/abc): bad op), "
        "1 checks skipped"
    ]
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    out = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert out.exit_code == 0
    assert "NetBox stored 3 checks, skipped 1, 2 errors, created 2, updated 0, obsoleted 1" in (
        out.output
    )


def test_summary_tolerates_empty_answer(env, monkeypatch):
    env.response = {}
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    out = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert out.exit_code == 0 and out.output.startswith("posted report for lablp:")


def test_unit_without_name_uses_full_hostname(env, monkeypatch):
    # I2: labgrid names an exporter without -n after the unshortened hostname
    monkeypatch.setattr(cycle.socket, "gethostname", lambda: "lablp.lan")
    report = cycle.run_once(_cfg(), dry_run=True)
    user = next(
        c for c in report["configs"] if c["path"].endswith("/.config/labgrid/exporter.yaml")
    )
    assert user["exporter"] == "lablp.lan"
    assert report["host"] == "lablp"


def test_run_once_netbox_down(env, monkeypatch):
    env.down = True
    with pytest.raises(NetBoxUnavailable):
        cycle.run_once(_cfg())
    assert env.reports == []
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    result = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert result.exit_code == 1
    assert len(result.output.strip().splitlines()) == 1


def test_cli_netbox_error_exits_1(env, monkeypatch):
    def bad(cfg, dry_run=False):
        raise NetBoxError(403, "forbidden")

    monkeypatch.setattr(agent_cli, "run_cycle", bad)
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    result = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert result.exit_code == 1
    assert "403" in result.output
    assert len(result.output.strip().splitlines()) == 1


def test_bad_board_does_not_stop_others(env):
    env.fail_spec = {"vpk180"}
    report = cycle.run_once(_cfg())
    bad = [c for c in report["checks"] if c["board"] == "vpk180"]
    assert sorted(c["level"] for c in bad) == [1, 2]
    for c in bad:
        assert c["status"] == "unknown"
        (item,) = c["items"]
        assert item["kind"] == "netbox" and item["item"] == "agent"
        assert "RuntimeError" in item["message"]
    assert not [p for p in report["proposals"] if p["board"] == "vpk180"]
    good = [c for c in report["checks"] if c["board"] == "tlab"]
    assert len(good) == 2 and len(good[0]["items"]) > 1
    assert "hunter2" not in json.dumps(report)


def test_missing_spec_proposes_missing_device(env):
    env.specs = {}
    report = cycle.run_once(_cfg())
    assert {p["kind"] for p in report["proposals"]} == {"missing-device"}
    assert all(c["status"] == "unknown" for c in report["checks"])


def test_boards_for_host_added_and_places_unknown_logged(env, monkeypatch):
    monkeypatch.setattr(
        cycle.coordinator, "list_places", lambda api: (_ for _ in ()).throw(OSError("down"))
    )
    env.boards = ["nobody"]
    env.specs = {}
    report = cycle.run_once(_cfg())
    assert _boards(report) == ["nobody"]


def test_dry_run_does_not_post(env):
    report = cycle.run_once(_cfg(), dry_run=True)
    assert report["report_version"] == 2
    assert env.reports == []


def test_hardware_is_redacted_dataclass_dict(env, monkeypatch):
    hw = HostHardware(serial=(SerialAdapter("/dev/x", "/dev/ttyUSB0", "a", "s", ""),))
    monkeypatch.setattr(cycle, "discover_local", lambda root="": hw)
    report = cycle.run_once(_cfg(), dry_run=True)
    assert report["hardware"]["serial"][0]["link"] == "/dev/x"


def test_agent_config_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NETBOX_URL", "http://nb")
    monkeypatch.setenv("NETBOX_TOKEN", "tok")
    monkeypatch.setenv("LG_COORDINATOR", "c:1")
    monkeypatch.setenv("AGENT_HOST", "h1")
    monkeypatch.setenv("LG_EXPORTER_CONFIGS", str(tmp_path))
    monkeypatch.delenv("AGENT_HOST_DEVICE", raising=False)
    cfg = cycle.AgentConfig.from_env()
    assert (cfg.host, cfg.host_device, cfg.exporter_configs_dir) == ("h1", "h1", tmp_path)
    monkeypatch.delenv("AGENT_HOST")
    monkeypatch.setattr(cycle.socket, "gethostname", lambda: "box.lan")
    cfg = cycle.AgentConfig.from_env()
    assert (cfg.host, cfg.exporter_hostname) == ("box", None)  # short host; full exporter name
    monkeypatch.delenv("NETBOX_URL")
    with pytest.raises(SystemExit):
        cycle.AgentConfig.from_env()


# --- clients ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code, url="http://nb/x"):
    import io
    import urllib.error

    return urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(b"{}"))


def test_client_auth_and_spec_404(monkeypatch):
    seen = []

    def fake(req, timeout=None, context=None):
        seen.append(req)
        raise _http_error(404)

    monkeypatch.setattr(clients.urllib.request, "urlopen", fake)
    c = clients.NetBoxAgentClient("http://nb/", "nbt_k.tok")
    assert c.spec("a b") is None
    assert seen[0].full_url == "http://nb/api/plugins/dut/specs/a%20b/"
    assert seen[0].get_header("Authorization") == "Bearer nbt_k.tok"
    assert clients.NetBoxAgentClient("http://nb", "abc")._auth == "Token abc"


@pytest.mark.parametrize("code, exc", [(500, NetBoxUnavailable), (403, NetBoxError)])
def test_client_http_errors(monkeypatch, code, exc):
    def fake(req, timeout=None, context=None):
        raise _http_error(code)

    monkeypatch.setattr(clients.urllib.request, "urlopen", fake)
    c = clients.NetBoxAgentClient("http://nb", "t")
    with pytest.raises(exc) as e:
        c.setups()
    if exc is NetBoxError:
        assert not isinstance(e.value, NetBoxUnavailable) and e.value.status == 403


def test_client_connection_error_is_unavailable(monkeypatch):
    def fake(req, timeout=None, context=None):
        raise OSError("refused")

    monkeypatch.setattr(clients.urllib.request, "urlopen", fake)
    with pytest.raises(NetBoxUnavailable):
        clients.NetBoxAgentClient("http://nb", "t").report({})


def test_client_paginates(monkeypatch):
    pages = {
        "http://nb/api/plugins/dut/setups/": {"results": [{"slug": "a"}], "next": "http://nb/p2"},
        "http://nb/p2": {"results": [{"slug": "b"}], "next": None},
        "http://nb/api/plugins/dut/boards/?exporter_host=h": {
            "results": [{"device": {"name": "x"}}, {"device": {"name": "y"}}],
            "next": None,
        },
    }
    monkeypatch.setattr(
        clients.urllib.request,
        "urlopen",
        lambda req, timeout=None, context=None: _Resp(pages[req.full_url]),
    )
    c = clients.NetBoxAgentClient("http://nb", "t")
    assert [s["slug"] for s in c.setups()] == ["a", "b"]
    assert c.boards_for_host("h") == ["x", "y"]


def test_discover_local_runs_probe(monkeypatch):
    from adi_lg_plugins.tools.netbox import discover

    calls = []

    class R:
        returncode, stdout, stderr = (
            0,
            "banner\n"
            + json.dumps(
                {
                    "serial": [],
                    "jtag": [],
                    "sdmuxes": [],
                    "vivado": [],
                    "jtag_users": [],
                    "sdmux_users": [],
                }
            ),
            "",
        )

    monkeypatch.setattr(discover.subprocess, "run", lambda *a, **k: calls.append(a[0]) or R)
    assert discover.discover_local("/r") == HostHardware()
    assert calls[0][:2] == ["python3", "-c"] and calls[0][-1] == "/r"


@pytest.mark.skipif(not os.environ.get("NETBOX_DUT_REPO"), reason="NETBOX_DUT_REPO not set")
def test_golden_report_identical_to_netbox_dut():
    theirs = (
        Path(os.environ["NETBOX_DUT_REPO"]).expanduser() / "tests/contract/agent_report_v1.json"
    )
    assert GOLDEN.read_bytes() == theirs.read_bytes()


def test_cli_bad_token_one_line_no_token(monkeypatch):
    cfg = _cfg()
    cfg.netbox_token = "Token with spaces SECRETVALUE"
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: cfg))
    result = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert result.exit_code == 1
    assert len(result.output.strip().splitlines()) == 1
    assert "SECRETVALUE" not in result.output
    assert "ValueError" in result.output


def test_cli_probe_failure_one_line(env, monkeypatch):
    def boom(root=""):
        raise RuntimeError("the probe failed: no python3")

    monkeypatch.setattr(cycle, "discover_local", boom)
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: _cfg()))
    result = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert result.exit_code == 1
    assert result.output.strip().startswith("RuntimeError")
    assert len(result.output.strip().splitlines()) == 1


def test_places_failure_skips_other_coordinator_reads(env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        cycle.coordinator, "list_places", lambda api: (_ for _ in ()).throw(OSError("down"))
    )
    monkeypatch.setattr(cycle.coordinator, "list_resources", lambda api: calls.append("r") or [])
    monkeypatch.setattr(cycle.coordinator, "get_catalog", lambda api: calls.append("c") or {})
    cycle.run_once(_cfg(), dry_run=True)
    assert calls == []


def test_redact_recurses_into_tuples():
    from adi_lg_plugins.agent.redact import redact

    assert redact({"a": ({"password": "x"}, "y")}) == {"a": [{"password": "<redacted>"}, "y"]}


def _paged(monkeypatch, pages):
    seen = []

    def fake(req, timeout=None, context=None):
        seen.append(req)
        return _Resp(pages[req.full_url])

    monkeypatch.setattr(clients.urllib.request, "urlopen", fake)
    return seen


def test_client_next_link_stays_on_base(monkeypatch):
    # M12: a proxy may put another scheme/host in "next"; only its path and query are used,
    # so the token only ever goes to the configured base
    seen = _paged(
        monkeypatch,
        {
            "http://nb/api/plugins/dut/setups/": {
                "results": [{"slug": "a"}],
                "next": "https://evil.example:8443/api/plugins/dut/setups/?limit=50&offset=50",
            },
            "http://nb/api/plugins/dut/setups/?limit=50&offset=50": {
                "results": [{"slug": "b"}],
                "next": None,
            },
        },
    )
    c = clients.NetBoxAgentClient("http://nb", "secret")
    assert [s["slug"] for s in c.setups()] == ["a", "b"]
    assert [r.full_url for r in seen][1] == "http://nb/api/plugins/dut/setups/?limit=50&offset=50"
    assert all(urllib.parse.urlsplit(r.full_url).netloc == "nb" for r in seen)


def test_client_next_link_with_base_path(monkeypatch):
    seen = _paged(
        monkeypatch,
        {
            "https://h/netbox/api/plugins/dut/setups/": {
                "results": [],
                "next": "http://h/netbox/api/plugins/dut/setups/?offset=1",  # BASE_PATH kept
            },
            "https://h/netbox/api/plugins/dut/setups/?offset=1": {
                "results": [],
                "next": "http://h/api/plugins/dut/setups/?offset=2",  # proxy stripped it
            },
            "https://h/netbox/api/plugins/dut/setups/?offset=2": {"results": [], "next": None},
        },
    )
    clients.NetBoxAgentClient("https://h/netbox/", "t").setups()
    assert len(seen) == 3


def test_client_pagination_loop_is_refused(monkeypatch):
    _paged(
        monkeypatch,
        {"http://nb/api/plugins/dut/setups/": {"results": [], "next": "/api/plugins/dut/setups/"}},
    )
    with pytest.raises(NetBoxError):
        clients.NetBoxAgentClient("http://nb", "t").setups()


def test_client_report_empty_body_is_success(monkeypatch):
    class Empty(_Resp):
        def __init__(self):
            self.body = b""

        def read(self, *a):
            return b""

    monkeypatch.setattr(
        clients.urllib.request, "urlopen", lambda req, timeout=None, context=None: Empty()
    )
    assert clients.NetBoxAgentClient("http://nb", "t").report({}) == {}
