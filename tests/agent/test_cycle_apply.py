"""The apply step of an agent run: real HostOps on a temp root with a fake runner, fake
coordinator and fake NetBox. No real sudo, systemd, coordinator or NetBox."""

import copy
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from adi_lg_plugins.agent import apply, cycle
from adi_lg_plugins.agent import cli as agent_cli
from adi_lg_plugins.agent.clients import NetBoxUnavailable
from adi_lg_plugins.agent.hostops import SystemHostOps
from adi_lg_plugins.tools.netbox.discover import HostHardware

from .test_apply import FakeCoord
from .test_cycle import CONFIGS, FakeNetBox
from .test_hostops import FakeSystem

HERE = Path(__file__).parent
SPEC = json.loads((HERE / "board_spec_v1.json").read_text())
GOLDEN_V2 = HERE / "agent_report_v2.json"
NOW = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
HOST = SPEC["exporter_host"]  # mini2-host
BOARD = SPEC["board"]  # mini2
GROUP = "ZCU102_AD9081"
GEN = f"var/lib/labgrid/{BOARD}.yaml"
HANDMADE = f"var/lib/labgrid/{BOARD}.handmade.yaml"
STATE = "var/lib/labgrid/agent-state.json"
GEN_UNIT = f"labgrid-exporter@{BOARD}.service"
HAND_UNIT = "labgrid-exporter.service"
HAND = "/etc/labgrid/exporter.yaml"
PASSWORD = "pw-COORD-SECRET-7"

HAND_UNIT_TEXT = f"""\
[Service]
User=u
ExecStart=/opt/venv/bin/labgrid-exporter -c c:20408 -n lablp {HAND}
"""
TEMPLATE_UNIT_TEXT = """\
[Service]
User=u
ExecStart=/opt/venv/bin/labgrid-exporter -c c:20408 -n dut-%i /var/lib/labgrid/%i.yaml
"""
TLAB = """\
tlab:
  RawSerialPort:
    port: /dev/serial/by-id/usb-mini2-if00
    speed: 115200
"""
OTHER = """\
other:
  RawSerialPort:
    port: /dev/serial/by-id/usb-other-if00
"""


def api_match(pattern):
    parts = pattern.split("/")
    return {
        "exporter": parts[0],
        "group": parts[1],
        "cls": parts[2],
        "name": parts[3] if len(parts) > 3 else None,
        "rename": None,
    }


def place(name, patterns, acquired=None, user=None, tags=None):
    return {
        "name": name,
        "acquired": acquired,
        "acquired_username": user,
        "matches": [api_match(p) for p in patterns],
        "tags": tags or {},
    }


class Coord(FakeCoord):
    """FakeCoord whose places look like the REST API's (matches as dicts) for list_places."""

    def set_matches(self, name, patterns):
        self._call("set_matches", name, list(patterns))
        self.places[name]["matches"] = [api_match(p) for p in patterns]

    def create_place(self, name):
        super().create_place(name)
        self.places[name]["acquired_username"] = None

    def acquire(self, name):
        ok = super().acquire(name)
        if ok:
            self.places[name]["acquired_username"] = "agent"
        return ok

    def release(self, name):
        super().release(name)
        self.places[name]["acquired_username"] = None

    def api_places(self, api):
        return [copy.deepcopy(p) for p in self.places.values()]

    def writes(self):
        return [c for c in self.calls if c[0] not in ("get_place", "resources_ready")]


def write_tree(root: Path, hand_text: str):
    (root / "etc/systemd/system").mkdir(parents=True)
    (root / "etc/systemd/system/labgrid-exporter.service").write_text(HAND_UNIT_TEXT)
    (root / "etc/systemd/system/labgrid-exporter@.service").write_text(TEMPLATE_UNIT_TEXT)
    (root / "etc/labgrid").mkdir(parents=True)
    (root / "etc/labgrid/exporter.yaml").write_text(hand_text)
    (root / "var/lib/labgrid").mkdir(parents=True)


def snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


class Rig:
    def __init__(self, root, nb, coord, system, logins):
        self.root, self.nb, self.coord, self.system, self.logins = root, nb, coord, system, logins
        # this run's check 1 for the board, as the switch gate reads it; None keeps the real one
        # (drift here: the fake host's hand file is not what the spec renders)
        self.level1 = "pass"

    def cfg(self, **kw):
        values = dict(
            netbox_url="http://nb",
            netbox_token="t",
            coordinator="coord:20408",
            host="mini2",
            host_device=HOST,
            exporter_configs_dir=CONFIGS,
            root=str(self.root),
            coordinator_user="agent",
            coordinator_password=PASSWORD,
        )
        values.update(kw)
        return cycle.AgentConfig(**values)

    def spec(self, managed=True, **kw):
        spec = copy.deepcopy(SPEC)
        spec["managed"] = managed
        spec.update(kw)
        self.nb.specs[BOARD] = spec
        return spec

    def run(self, **kw):
        dry_run = kw.pop("dry_run", False)
        return cycle.run_cycle(self.cfg(**kw), dry_run=dry_run)

    def state(self):
        path = self.root / STATE
        return json.loads(path.read_text()) if path.exists() else {}


def _rig(tmp_path, monkeypatch, hand_text, places, active=(HAND_UNIT,)):
    root = tmp_path / "root"
    write_tree(root, hand_text)
    nb = FakeNetBox(boards=[BOARD])
    coord = Coord(places)
    system = FakeSystem(root, active=active)
    logins = []

    def login(api, user, password, timeout=15.0):
        logins.append((api, user))
        if password != PASSWORD:
            raise RuntimeError(f"login to {api} failed: 401 wrong password {password}")
        return "lg_session=agent"

    monkeypatch.delenv("ADI_LG_API", raising=False)
    monkeypatch.delenv("LG_API", raising=False)
    monkeypatch.setattr(cycle, "make_client", lambda cfg: nb)
    monkeypatch.setattr(cycle, "discover_local", lambda root="": HostHardware())
    monkeypatch.setattr(cycle.coordinator, "list_places", coord.api_places)
    monkeypatch.setattr(cycle.coordinator, "list_resources", lambda api: [])
    monkeypatch.setattr(cycle.coordinator, "get_catalog", lambda api: {"boards": {}})
    monkeypatch.setattr(cycle.coordinator, "login", login)
    monkeypatch.setattr(
        cycle,
        "make_host_ops",
        lambda cfg: SystemHostOps(cfg.root, runner=system, clock=system.clock),
    )
    monkeypatch.setattr(cycle, "make_coord_ops", lambda cfg, api, cookie, fresh: coord)
    monkeypatch.setattr(
        cycle,
        "make_is_active",
        lambda cfg, host: lambda unit, home: host.unit_active(unit) if home is None else None,
    )
    monkeypatch.setattr(cycle, "_now", lambda: NOW)
    rig = Rig(root, nb, coord, system, logins)
    real_check = cycle._check_board

    def check_board(name, *args):
        outcomes, props = real_check(name, *args)
        if rig.level1 is not None:
            outcomes = [dict(o, status=rig.level1) if o["level"] == 1 else o for o in outcomes]
        return outcomes, props

    monkeypatch.setattr(cycle, "_check_board", check_board)
    return rig


@pytest.fixture
def new_board(tmp_path, monkeypatch):
    """A wizard board: no hand config serves it and the coordinator has no place yet."""
    return _rig(tmp_path, monkeypatch, OTHER, {"other": place("other", ["lablp/other/*"])})


@pytest.fixture
def hand_board(tmp_path, monkeypatch):
    """An existing board served by the host's hand-written exporter (lablp/tlab)."""
    return _rig(tmp_path, monkeypatch, TLAB, {BOARD: place(BOARD, ["lablp/tlab/*"])})


def _applies(result):
    return result.report["applies"]


# --- the brief's tests -----------------------------------------------------------------------


def test_managed_board_is_applied_and_reported(new_board):
    rig = new_board
    rig.spec(managed=True)
    result = rig.run()
    report = result.report
    assert report["report_version"] == 2
    (entry,) = report["applies"]
    assert entry["board"] == BOARD and entry["status"] == "in_sync", entry
    assert entry["at"] == "2026-12-14T12:00:00Z"
    text = (rig.root / GEN).read_text()
    assert text.startswith(f"## Generated by adi-lg agent from NetBox device {BOARD}.")
    assert entry["applied_hash"] == apply.body_hash(apply.file_body(text))
    assert rig.system.sudo_calls() == [
        ["sudo", "-n", "systemctl", "enable", GEN_UNIT],
        ["sudo", "-n", "systemctl", "start", GEN_UNIT],
    ]
    assert ("create_place", BOARD) in rig.coord.calls
    assert ("set_matches", BOARD, [f"dut-{BOARD}/{GROUP}/*"]) in rig.coord.calls
    assert rig.coord.places[BOARD]["acquired"] is None  # released
    assert rig.state()[BOARD]["applied"] == entry["applied_hash"]
    assert rig.logins == [("coord:8000", "agent")]
    assert rig.nb.reports == [report]
    assert result.errors == []

    # next run: the generated config is found (exporter dut-mini2) and nothing changes
    rig.system.calls.clear()
    rig.coord.calls.clear()
    again = rig.run()
    assert [a["status"] for a in again.report["applies"]] == ["in_sync"]
    assert rig.system.sudo_calls() == [] and rig.coord.writes() == []
    gen = [c for c in again.report["configs"] if c["path"] == f"/{GEN}"]
    assert gen and gen[0]["exporter"] == f"dut-{BOARD}"
    assert again.errors == []


def test_unmanaged_board_untouched(hand_board):
    rig = hand_board
    rig.spec(managed=False)
    before = snapshot(rig.root)
    result = rig.run()
    assert result.report["applies"] == []
    assert result.report["report_version"] == 2
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []
    assert snapshot(rig.root) == before


def test_unmanaged_after_switch_is_reverted(hand_board):
    rig = hand_board
    rig.spec(managed=True)
    first = rig.run()
    assert [a["status"] for a in _applies(first)] == ["in_sync"], _applies(first)
    assert rig.state()[BOARD]["switched"] is True
    assert yaml.safe_load((rig.root / "etc/labgrid/exporter.yaml").read_text()) == {}
    assert (rig.root / HANDMADE).exists()
    assert ["sudo", "-n", "/usr/local/sbin/adi-lg-hand-file", HAND] in rig.system.calls
    assert rig.coord.places[BOARD]["matches"] == [api_match(f"dut-{BOARD}/{GROUP}/*")]

    rig.spec(managed=False)
    rig.system.calls.clear()
    second = rig.run()
    assert [(a["status"], a["message"]) for a in _applies(second)] == [("not_managed", "")]
    assert yaml.safe_load((rig.root / "etc/labgrid/exporter.yaml").read_text()) == yaml.safe_load(
        TLAB
    )
    assert ["sudo", "-n", "systemctl", "restart", HAND_UNIT] in rig.system.calls
    assert ["sudo", "-n", "systemctl", "stop", GEN_UNIT] in rig.system.calls
    assert ["sudo", "-n", "systemctl", "disable", GEN_UNIT] in rig.system.calls
    assert rig.coord.places[BOARD]["matches"] == [api_match("lablp/tlab/*")]
    assert (rig.root / (GEN + ".stopped")).exists() and not (rig.root / GEN).exists()
    assert BOARD not in rig.state()

    # not managed and forgotten: later runs leave it alone
    rig.system.calls.clear()
    rig.coord.calls.clear()
    third = rig.run()
    assert _applies(third) == [] and rig.system.sudo_calls() == [] and rig.coord.calls == []


def test_no_coordinator_login_keeps_everything(hand_board, caplog):
    rig = hand_board
    caplog.set_level(logging.DEBUG, logger="adi_lg_plugins")
    rig.spec(managed=True)
    before = snapshot(rig.root)
    for kw, logged_in in (
        ({"coordinator_user": None, "coordinator_password": None}, False),
        ({"coordinator_password": "wrong"}, True),
    ):
        rig.logins.clear()
        result = rig.run(**kw)
        (entry,) = _applies(result)
        assert entry["status"] == "pending"
        assert entry["message"].startswith("coordinator login failed")
        assert bool(rig.logins) is logged_in
        assert any(e.startswith("coordinator login failed") for e in result.errors)
        assert rig.system.sudo_calls() == [] and rig.coord.calls == []
        assert snapshot(rig.root) == before
        assert rig.nb.reports[-1] is result.report
    assert "wrong" not in caplog.text and "wrong" not in json.dumps(rig.nb.reports)


def test_netbox_down_applies_nothing(hand_board, monkeypatch):
    rig = hand_board
    rig.spec(managed=True)
    before = snapshot(rig.root)
    rig.nb.down = True
    with pytest.raises(NetBoxUnavailable):
        rig.run()
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []

    # one spec fetch fails: no apply at all this run, the managed boards are pending
    rig.nb.down = False
    rig.nb.boards = [BOARD, "other"]
    rig.nb.unavailable_spec = {"other"}
    result = rig.run()
    assert [(a["status"], a["message"]) for a in _applies(result)] == [
        ("pending", "NetBox unreachable; nothing applied")
    ]
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []
    assert snapshot(rig.root) == before


def test_coordinator_down_applies_nothing(hand_board, monkeypatch):
    rig = hand_board
    rig.spec(managed=True)
    before = snapshot(rig.root)

    def down(api):
        raise OSError("refused")

    monkeypatch.setattr(cycle.coordinator, "list_places", down)
    result = rig.run()
    assert [(a["status"], a["message"]) for a in _applies(result)] == [
        ("pending", "coordinator unreachable; nothing applied")
    ]
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []
    assert snapshot(rig.root) == before


@pytest.mark.parametrize("fixture, verb", [("new_board", "apply"), ("hand_board", "switch")])
def test_dry_run_changes_nothing(request, fixture, verb):
    rig = request.getfixturevalue(fixture)
    rig.spec(managed=True)
    before = snapshot(rig.root)
    result = rig.run(dry_run=True)
    assert [(a["status"], a["message"]) for a in _applies(result)] == [
        ("pending", f"dry run: would {verb}")
    ]
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []
    assert rig.nb.reports == []
    assert snapshot(rig.root) == before


def test_dry_run_reports_in_sync_and_stop_managing(hand_board):
    rig = hand_board
    rig.spec(managed=True)
    rig.run()
    before = snapshot(rig.root)
    rig.system.calls.clear()
    rig.coord.calls.clear()
    assert [a["status"] for a in _applies(rig.run(dry_run=True))] == ["in_sync"]
    rig.spec(managed=False)
    assert [(a["status"], a["message"]) for a in _applies(rig.run(dry_run=True))] == [
        ("pending", "dry run: would stop managing")
    ]
    assert rig.system.sudo_calls() == [] and rig.coord.calls == []
    assert snapshot(rig.root) == before


def test_report_applies_have_no_values(new_board, monkeypatch, caplog):
    rig = new_board
    caplog.set_level(logging.DEBUG, logger="adi_lg_plugins")
    secret = "SECRET-VALUE-42"
    real = cycle.render_spec

    def render_with_secret(spec, hardware, configs_dir, redact=True):
        groups = real(spec, hardware, configs_dir, redact=redact)
        groups[GROUP]["NetworkService"]["password"] = "<redacted>" if redact else secret
        return groups

    monkeypatch.setattr(cycle, "render_spec", render_with_secret)
    monkeypatch.setenv("LG_COORDINATOR_PASSWORD", PASSWORD)
    rig.spec(managed=True)
    # the place write fails with the secret in the error text: rolled back, failed
    rig.coord.raise_on["set_matches"] = RuntimeError(f"boom {secret} {PASSWORD}")
    result = rig.run()
    (entry,) = _applies(result)
    assert entry["status"] == "failed"
    assert entry["message"].startswith("apply raised RuntimeError")
    # the file itself was written unredacted (then rolled back: stop and disable)
    assert ["sudo", "-n", "systemctl", "disable", GEN_UNIT] in rig.system.calls
    # a wrong login whose error quotes the password
    result2 = rig.run(coordinator_password="wrong-" + PASSWORD)
    everything = (
        json.dumps(rig.nb.reports) + caplog.text + "\n".join(result.errors + result2.errors)
    )
    for value in (secret, PASSWORD):
        assert value not in everything
    # the failures were logged (by type name), so the absence above means something
    assert "apply raised RuntimeError" in caplog.text
    assert "coordinator login failed (RuntimeError)" in caplog.text
    assert PASSWORD not in repr(rig.cfg())


def test_managed_file_is_written_unredacted(new_board, monkeypatch):
    rig = new_board
    secret = "SECRET-VALUE-43"
    real = cycle.render_spec

    def render_with_secret(spec, hardware, configs_dir, redact=True):
        groups = real(spec, hardware, configs_dir, redact=redact)
        groups[GROUP]["NetworkService"]["password"] = "<redacted>" if redact else secret
        return groups

    monkeypatch.setattr(cycle, "render_spec", render_with_secret)
    rig.spec(managed=True)
    rig.run()
    assert secret in (rig.root / GEN).read_text()
    assert secret not in json.dumps(rig.nb.reports)


@pytest.mark.skipif(not os.environ.get("NETBOX_DUT_REPO"), reason="NETBOX_DUT_REPO not set")
def test_golden_v2_report_identical_to_netbox_dut():
    theirs = (
        Path(os.environ["NETBOX_DUT_REPO"]).expanduser() / "tests/contract/agent_report_v2.json"
    )
    assert GOLDEN_V2.read_bytes() == theirs.read_bytes()


@pytest.mark.skipif(not os.environ.get("NETBOX_DUT_REPO"), reason="NETBOX_DUT_REPO not set")
def test_golden_spec_identical_to_netbox_dut():
    theirs = Path(os.environ["NETBOX_DUT_REPO"]).expanduser() / "tests/contract/board_spec_v1.json"
    assert (HERE / "board_spec_v1.json").read_bytes() == theirs.read_bytes()


def test_report_matches_golden_v2_shape(new_board):
    rig = new_board
    rig.spec(managed=True)
    report = rig.run().report
    golden = json.loads(GOLDEN_V2.read_text())
    assert list(report) == list(golden)
    assert report["report_version"] == golden["report_version"] == 2
    assert set(report["applies"][0]) == set(golden["applies"][0])


# --- rulings ---------------------------------------------------------------------------------


def test_stale_hold_of_the_agent_is_released_first(new_board):
    """R8: a place this agent's user holds (a crashed run) is released before applying."""
    rig = new_board
    rig.coord.places[BOARD] = place(BOARD, [], acquired="api/coord", user="agent")
    rig.coord.places["far"] = place("far", ["elsewhere/x/*"], acquired="api/coord", user="agent")
    rig.spec(managed=True)
    result = rig.run()
    assert [a["status"] for a in _applies(result)] == ["in_sync"]
    releases = [c for c in rig.coord.calls if c[0] == "release"]
    assert releases[0] == ("release", BOARD)
    assert ("release", "far") not in rig.coord.calls  # another host's place is not ours


def test_place_held_by_someone_else_is_pending(new_board):
    rig = new_board
    rig.coord.places[BOARD] = place(BOARD, [], acquired="ci/runner", user="ci")
    rig.spec(managed=True)
    (entry,) = _applies(rig.run())
    assert entry["status"] == "pending"
    assert ("release", BOARD) not in rig.coord.calls
    assert rig.system.sudo_calls() == []


def test_board_of_another_exporter_host_is_ignored(new_board):
    """R16: only boards whose NetBox exporter host is this host are touched."""
    rig = new_board
    rig.spec(managed=True, exporter_host="elsewhere")
    result = rig.run()
    assert _applies(result) == []
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []


def test_failed_revert_keeps_the_board_marked_until_manage(hand_board):
    """R26: a failed Stop managing keeps the board (marked), is not retried every run, and
    Manage then Stop managing tries it again."""
    rig = hand_board
    rig.spec(managed=True)
    rig.run()
    applied = rig.state()[BOARD]["applied"]
    rig.spec(managed=False)
    rig.system.fail.add(("restart", HAND_UNIT))
    (entry,) = _applies(rig.run())
    assert entry["status"] == "failed"
    assert entry["message"].startswith("host exporter did not restart")
    state = rig.state()[BOARD]
    assert state["switched"] is True and state["applied"] == applied
    assert state["revert_failed"] == applied
    assert state["revert_reason"] == entry["message"]

    # the next run does not try again: nothing on the host or the coordinator changes
    rig.system.calls.clear()
    rig.coord.calls.clear()
    (entry,) = _applies(rig.run())
    assert entry["status"] == "failed"
    assert entry["message"].startswith(
        "Stop managing failed; to retry, press Manage, then Stop managing (host exporter"
    )
    assert entry["applied_hash"] == applied
    assert rig.system.sudo_calls() == [] and rig.coord.writes() == []

    # Manage clears the mark (the board still runs on dut-<board>: in sync, nothing to do)
    rig.system.fail.clear()
    rig.spec(managed=True)
    (entry,) = _applies(rig.run())
    assert entry["status"] == "in_sync", entry
    assert "revert_failed" not in rig.state()[BOARD]

    # and Stop managing again reverts
    rig.spec(managed=False)
    (entry,) = _applies(rig.run())
    assert (entry["status"], entry["message"]) == ("not_managed", "")
    assert BOARD not in rig.state()
    assert rig.coord.places[BOARD]["matches"] == [api_match("lablp/tlab/*")]


def test_failed_revert_mark_is_not_written_on_a_dry_run(hand_board):
    rig = hand_board
    rig.spec(managed=True)
    rig.run()
    rig.spec(managed=False)
    rig.system.fail.add(("restart", HAND_UNIT))
    rig.run()
    assert "revert_failed" in rig.state()[BOARD]
    rig.spec(managed=True)
    before = snapshot(rig.root)
    assert [a["status"] for a in _applies(rig.run(dry_run=True))] == ["in_sync"]
    assert snapshot(rig.root) == before  # the mark is cleared only by a real run


def test_pending_revert_keeps_the_board(hand_board):
    rig = hand_board
    rig.spec(managed=True)
    rig.run()
    rig.spec(managed=False)
    rig.coord.places[BOARD]["acquired"] = "ci/runner"
    rig.coord.places[BOARD]["acquired_username"] = "ci"
    (entry,) = _applies(rig.run())
    assert entry["status"] == "pending"
    assert rig.state()[BOARD]["switched"] is True


def test_switch_interrupted_after_hand_edit_continues_as_switched(hand_board):
    """R15: a saved hand config and a hand file without the group: the switch got that far."""
    rig = hand_board
    (rig.root / HANDMADE).write_text("# match: lablp/tlab/*\n" + TLAB)
    (rig.root / "etc/labgrid/exporter.yaml").write_text("{}\n")
    rig.spec(managed=True)
    result = rig.run()
    assert [a["status"] for a in _applies(result)] == ["in_sync"], _applies(result)
    assert rig.state()[BOARD]["switched"] is True
    hand_writes = [c for c in rig.system.calls if "/usr/local/sbin/adi-lg-hand-file" in c]
    assert hand_writes == []  # apply_board, not switch_board


def test_spec_fetch_failure_is_not_unmanaged(hand_board):
    rig = hand_board
    rig.spec(managed=True)
    rig.run()
    rig.nb.boards = [BOARD, "other"]
    rig.nb.fail_spec = {BOARD}  # NetBox errors for this board only: not "managed: false"
    rig.system.calls.clear()
    result = rig.run()
    assert _applies(result) == []
    assert rig.system.sudo_calls() == []
    assert rig.state()[BOARD]["switched"] is True


def test_no_work_needs_no_coordinator_login(new_board):
    rig = new_board
    rig.spec(managed=False)
    result = rig.run(coordinator_user=None, coordinator_password=None)
    assert result.errors == [] and rig.logins == []


# --- config and CLI --------------------------------------------------------------------------


def test_agent_config_coordinator_login_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NETBOX_URL", "http://nb")
    monkeypatch.setenv("NETBOX_TOKEN", "tok")
    monkeypatch.setenv("LG_COORDINATOR", "c:1")
    monkeypatch.setenv("LG_EXPORTER_CONFIGS", str(tmp_path))
    monkeypatch.delenv("LG_COORDINATOR_USER", raising=False)
    monkeypatch.delenv("LG_COORDINATOR_PASSWORD", raising=False)
    cfg = cycle.AgentConfig.from_env()
    assert (cfg.coordinator_user, cfg.coordinator_password) == (None, None)
    monkeypatch.setenv("LG_COORDINATOR_USER", "agent")
    monkeypatch.setenv("LG_COORDINATOR_PASSWORD", PASSWORD)
    cfg = cycle.AgentConfig.from_env()
    assert (cfg.coordinator_user, cfg.coordinator_password) == ("agent", PASSWORD)
    assert PASSWORD not in repr(cfg)


def test_cli_summary_counts_applies(new_board, monkeypatch):
    rig = new_board
    rig.spec(managed=True)
    monkeypatch.setattr(agent_cli.AgentConfig, "from_env", classmethod(lambda cls: rig.cfg()))
    out = CliRunner().invoke(agent_cli.agent_group, ["once"])
    assert out.exit_code == 0, out.output
    assert out.output.startswith("posted report for mini2:")
    assert "applies: in_sync 1" in out.output
    assert PASSWORD not in out.output


# --- fix round 1: names, state file, lock ----------------------------------------------------


@pytest.mark.parametrize(
    "bad", ["*", "a?b", "a[b]", "x/y", "-x", "a b", "mini2.handmade", "b.prev"]
)
def test_unusable_board_name_is_refused(new_board, bad):
    rig = new_board
    spec = rig.spec(managed=True, board=bad)
    rig.nb.specs = {bad: spec}
    rig.nb.boards = [bad]
    result = rig.run()
    assert [(a["board"], a["status"], a["message"]) for a in _applies(result)] == [
        (bad, "failed", "board name is not usable")
    ]
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []
    assert not (rig.root / STATE).exists()


def test_unusable_name_does_not_stop_a_good_board(new_board):
    rig = new_board
    good = rig.spec(managed=True)
    rig.nb.specs["*"] = dict(good, board="*")
    rig.nb.boards = ["*", BOARD]
    statuses = {a["board"]: a["status"] for a in _applies(rig.run())}
    assert statuses == {"*": "failed", BOARD: "in_sync"}
    assert all("*" not in arg for call in rig.system.sudo_calls() for arg in call)


def test_corrupt_state_file_still_reports(hand_board):
    rig = hand_board
    rig.spec(managed=True)
    (rig.root / STATE).write_text("{not json")
    before = snapshot(rig.root)
    result = rig.run()
    assert [(a["status"], a["message"]) for a in _applies(result)] == [
        ("pending", "agent state unreadable")
    ]
    assert any(e.startswith("agent state unreadable (JSONDecodeError)") for e in result.errors)
    assert rig.nb.reports == [result.report] and result.report["checks"]
    assert rig.system.sudo_calls() == [] and rig.coord.calls == [] and rig.logins == []
    assert snapshot(rig.root) == before


def test_busy_lock_applies_nothing(hand_board):
    import fcntl

    rig = hand_board
    rig.spec(managed=True)
    lock = rig.root / "var/lib/labgrid/agent.lock"
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another run is applying
        before = snapshot(rig.root)
        result = rig.run()
        assert [(a["status"], a["message"]) for a in _applies(result)] == [
            ("pending", "another agent run is applying")
        ]
        # logging in changes nothing; no release, acquire or host command while it is busy
        assert rig.system.sudo_calls() == [] and rig.coord.calls == []
        assert snapshot(rig.root) == before
        assert rig.nb.reports == [result.report]
    # released by the other run: the next run applies
    assert [a["status"] for a in _applies(rig.run())] == ["in_sync"]


def test_the_lock_is_held_for_the_whole_apply_step(new_board, monkeypatch):
    import fcntl

    rig = new_board
    rig.spec(managed=True)
    lock = rig.root / "var/lib/labgrid/agent.lock"
    seen = []
    real = cycle._apply_boards

    def probe(*a, **k):
        with open(lock) as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
            except BlockingIOError:
                seen.append("held")
        return real(*a, **k)

    monkeypatch.setattr(cycle, "_apply_boards", probe)
    rig.run()
    assert seen == ["held"]
    with open(lock) as other:  # released afterwards
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_unrenderable_board_is_failed_and_nothing_is_written(new_board):
    """A spec the renderer refuses (e.g. a JTAG serial_path that isn't a cable serial)."""
    rig = new_board
    spec = rig.spec(managed=True)
    spec["connections"]["jtag"] = {"dut_port": "JTAG", "serial_path": "/dev/ttyUSB3"}
    result = rig.run()
    (entry,) = _applies(result)
    assert entry["status"] == "failed"
    assert entry["message"] == "the board spec could not be rendered (RenderError)"
    assert "/dev/ttyUSB3" not in json.dumps(entry)
    assert not (rig.root / GEN).exists()
    assert rig.system.sudo_calls() == [] and rig.coord.writes() == []


# --- final review fixes ----------------------------------------------------------------------


def test_place_on_an_exporter_this_host_does_not_run_is_not_applied(new_board):
    """The place exists and matches an exporter none of this host's configs can be tied to:
    a fresh apply would start a second exporter for the board with nothing saved to undo."""
    rig = new_board
    rig.coord.places[BOARD] = place(BOARD, ["elsewhere/tlab/*"])
    rig.spec(managed=True)
    result = rig.run()
    (entry,) = _applies(result)
    assert (entry["status"], entry["message"]) == (
        "failed",
        "place points at an exporter this host does not run",
    )
    assert rig.system.sudo_calls() == [] and rig.coord.writes() == []
    assert not (rig.root / GEN).exists()
    assert BOARD not in rig.state()  # not recorded: retried once the place is fixed


def test_place_already_on_the_board_exporter_is_applied(new_board):
    rig = new_board
    rig.coord.places[BOARD] = place(BOARD, [f"dut-{BOARD}/{GROUP}/*"])
    rig.spec(managed=True)
    assert [a["status"] for a in _applies(rig.run())] == ["in_sync"]


def test_board_in_the_state_file_is_applied_whatever_its_match(new_board):
    """A board the agent already handles here (e.g. its match was edited by hand) is put back."""
    rig = new_board
    rig.spec(managed=True)
    assert [a["status"] for a in _applies(rig.run())] == ["in_sync"]
    rig.coord.places[BOARD]["matches"] = [api_match("elsewhere/tlab/*")]
    (rig.root / GEN).unlink()
    assert [a["status"] for a in _applies(rig.run())] == ["in_sync"]
    assert rig.coord.places[BOARD]["matches"] == [api_match(f"dut-{BOARD}/{GROUP}/*")]


@pytest.mark.parametrize("level1", ["drift", "unknown", None])
def test_switch_needs_this_runs_check_1_to_pass(hand_board, level1):
    rig = hand_board
    rig.level1 = level1  # None: the real check, which drifts on this fake host
    rig.spec(managed=True)
    before = snapshot(rig.root)
    result = rig.run()
    (entry,) = _applies(result)
    assert (entry["status"], entry["message"]) == ("pending", "check 1 does not pass yet")
    assert rig.system.sudo_calls() == [] and rig.coord.writes() == []
    after = snapshot(rig.root)
    after.pop("var/lib/labgrid/agent.lock", None)  # the apply step's lock, empty
    assert after == before
    assert BOARD not in rig.state()
    # a dry run says the same
    assert [(a["status"], a["message"]) for a in _applies(rig.run(dry_run=True))] == [
        ("pending", "check 1 does not pass yet")
    ]


def test_unusable_apply_directory_still_reports(hand_board, monkeypatch):
    rig = hand_board
    rig.spec(managed=True)

    def no_lock(self):
        raise PermissionError(13, "Permission denied", "/var/lib/labgrid/agent.lock")

    monkeypatch.setattr(SystemHostOps, "apply_lock", no_lock)
    before = snapshot(rig.root)
    result = rig.run()
    assert [(a["status"], a["message"]) for a in _applies(result)] == [
        ("pending", "apply directory unusable")
    ]
    assert any(e.startswith("apply directory unusable (PermissionError)") for e in result.errors)
    assert rig.nb.reports == [result.report] and result.report["checks"]
    assert rig.system.sudo_calls() == [] and rig.coord.writes() == []
    assert snapshot(rig.root) == before


def test_report_names_the_netbox_host_device(new_board):
    """The boards are selected by AGENT_HOST_DEVICE; the report names that device for NetBox."""
    rig = new_board
    rig.spec(managed=True)
    report = rig.run(host="mini2", host_device=HOST).report
    assert report["host"] == "mini2"
    assert report["host_device"] == HOST != "mini2"


def test_agent_unit_start_timeout_covers_a_switch():
    """A run applies boards one after another (two 60 s waits each, plus systemctl calls); a
    timeout SIGTERM would cut a switch short without its undo."""
    unit = (HERE.parents[1] / "exporter_configs/agent/adi-lg-agent.service").read_text()
    timeouts = [line for line in unit.splitlines() if line.startswith("TimeoutStartSec=")]
    assert timeouts == ["TimeoutStartSec=900"]


# --- the run that applies reports the state after the apply -----------------------------------


def _seen(result):
    """What NetBox gets about the host's boards, apart from the applies themselves."""
    report = result.report
    return report["configs"], report["checks"], report["proposals"]


@pytest.mark.parametrize("fixture", ["new_board", "hand_board"])
def test_the_applying_run_reports_what_the_next_run_sees(request, fixture):
    # A report built from the scan taken before the apply asks NetBox to undo the change it
    # just made (a set-ip back to the old address, a place match back to the hand exporter).
    rig = request.getfixturevalue(fixture)
    rig.spec(managed=True)
    first = rig.run()
    assert [a["status"] for a in first.report["applies"]] == ["in_sync"]
    assert any(c["path"] == f"/{GEN}" for c in first.report["configs"])
    rig.coord.calls.clear()
    second = rig.run()
    assert rig.coord.writes() == []  # the second run changes nothing
    assert _seen(first) == _seen(second)


def test_a_new_address_is_reported_after_its_apply(new_board):
    # the nuc/lablp case: the board's primary IP changes in NetBox
    rig = new_board
    rig.spec(managed=True)
    rig.run()
    rig.spec(managed=True, target_ip="10.0.0.158")
    first = rig.run()
    assert "10.0.0.158" in (rig.root / GEN).read_text()
    assert [p for p in first.report["proposals"] if "10.0.0.157" in json.dumps(p)] == []
    assert _seen(first) == _seen(rig.run())


def test_nothing_applied_reads_the_coordinator_once(new_board, monkeypatch):
    rig = new_board
    rig.spec(managed=True)
    rig.run()
    reads = []
    real = cycle.coordinator.list_places
    monkeypatch.setattr(
        cycle.coordinator, "list_places", lambda api: reads.append(api) or real(api)
    )
    rig.run()
    assert len(reads) == 1


def test_dry_run_reads_the_coordinator_once(hand_board, monkeypatch):
    rig = hand_board
    rig.spec(managed=True)
    reads = []
    real = cycle.coordinator.list_places
    monkeypatch.setattr(
        cycle.coordinator, "list_places", lambda api: reads.append(api) or real(api)
    )
    rig.run(dry_run=True)
    assert len(reads) == 1


def test_coordinator_gone_after_the_apply_makes_the_board_unknown(new_board, monkeypatch):
    rig = new_board
    rig.spec(managed=True)
    real = cycle.coordinator.list_places
    reads = []

    def places(api):
        reads.append(api)
        if len(reads) > 1:
            raise ConnectionError("down")
        return real(api)

    monkeypatch.setattr(cycle.coordinator, "list_places", places)
    result = rig.run()
    assert [a["status"] for a in result.report["applies"]] == ["in_sync"]
    mine = [c for c in result.report["checks"] if c["board"] == BOARD]
    assert mine and all(c["status"] == "unknown" for c in mine)
    assert [p for p in result.report["proposals"] if p.get("board") == BOARD] == []
