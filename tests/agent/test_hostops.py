"""The real HostOps and the coordinator adapter, with a fake runner and a fake REST API."""

import copy
import stat
import subprocess
from pathlib import Path

import pytest

from adi_lg_plugins.agent import hostops
from adi_lg_plugins.agent.hostops import RestCoordinatorOps, SystemHostOps

HELPER = "/usr/local/sbin/adi-lg-hand-file"
UNIT = "labgrid-exporter@b.service"
HAND_UNIT = "labgrid-exporter.service"


class FakeSystem:
    """``subprocess.run`` stand-in for systemctl, ``systemctl show`` and the hand-file helper.

    Keeps its own monotonic clock (seconds); a start or restart moves it on and records the
    unit's ``ActiveEnterTimestampMonotonic`` (microseconds) unless the unit is in ``lag``.
    """

    def __init__(self, root, active=(), helper=HELPER):
        self.root = Path(root)
        self.helper = helper
        self.active = set(active)
        self.enabled = set()
        self.entered = {unit: 1 for unit in active}
        self.calls = []
        self.inputs = []
        self.fail = set()  # (verb, unit) pairs that exit non-zero; ("helper", path) too
        self.lag = set()  # units whose restart does not (yet) show a new ActiveEnter time
        self.raise_timeout = False
        self.t = 100.0

    def clock(self):
        return self.t

    def sudo_calls(self):
        return [c for c in self.calls if c[0] == "sudo"]

    def _result(self, argv, rc=0, out=""):
        return subprocess.CompletedProcess(argv, rc, out, "")

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        if self.raise_timeout:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 1)
        if argv[:2] == ["sudo", "-n"] and argv[2] == self.helper:
            path = argv[3]
            self.inputs.append((path, kwargs.get("input")))
            if ("helper", path) in self.fail:
                return self._result(argv, 1)
            target = self.root / path.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(kwargs.get("input") or "")
            return self._result(argv)
        if argv[:3] == ["sudo", "-n", "systemctl"]:
            verb, unit = argv[3], argv[4]
            if (verb, unit) in self.fail:
                return self._result(argv, 1)
            if verb in ("start", "restart"):
                self.t += 0.5
                self.active.add(unit)
                if unit not in self.lag:
                    self.entered[unit] = int(self.t * 1_000_000)
            elif verb == "stop":
                self.active.discard(unit)
            elif verb == "enable":
                self.enabled.add(unit)
            elif verb == "disable":
                self.enabled.discard(unit)
            return self._result(argv)
        if argv[:2] == ["systemctl", "is-active"]:
            on = argv[2] in self.active
            return self._result(argv, 0 if on else 3, "active\n" if on else "inactive\n")
        if argv[:2] == ["systemctl", "show"]:
            unit = argv[-1]
            return self._result(argv, 0, f"{self.entered.get(unit, 0)}\n")
        raise AssertionError(f"unexpected command {argv}")


@pytest.fixture
def system(tmp_path):
    return FakeSystem(tmp_path, active={HAND_UNIT})


@pytest.fixture
def host(tmp_path, system):
    return SystemHostOps(str(tmp_path), runner=system, clock=system.clock)


# --- HostOps ---------------------------------------------------------------------------------


def test_defaults_are_the_documented_paths():
    assert hostops.LABGRID_DIR == "/var/lib/labgrid"
    assert hostops.HAND_HELPER == HELPER
    h = SystemHostOps()
    assert (h.root, h.base_dir, h.helper) == ("", "/var/lib/labgrid", HELPER)


def test_systemctl_argv_is_exactly_what_sudoers_allows(host, system):
    assert host.systemctl("restart", UNIT) is True
    assert system.calls == [["sudo", "-n", "systemctl", "restart", UNIT]]
    system.fail.add(("stop", UNIT))
    assert host.systemctl("stop", UNIT) is False


def test_systemctl_refuses_other_units_and_verbs(host, system):
    with pytest.raises(ValueError):
        host.systemctl("restart", "sshd.service")
    for glob_unit in (
        "labgrid-exporter@*.service",
        "labgrid-exporter@a?b.service",
        "labgrid-exporter@[ab].service",
        "labgrid-exporter@a\\x2fb.service",
    ):
        with pytest.raises(ValueError):
            host.systemctl("stop", glob_unit)
    with pytest.raises(ValueError):
        host.systemctl("mask", UNIT)
    assert system.calls == []


def test_systemctl_timeout_is_a_failure(host, system):
    system.raise_timeout = True
    assert host.systemctl("restart", UNIT) is False


def test_unit_active(host, system):
    assert host.unit_active(HAND_UNIT) is True
    assert host.unit_active(UNIT) is False
    assert system.calls[0] == ["systemctl", "is-active", HAND_UNIT]
    assert system.sudo_calls() == []


def test_write_atomic_under_the_base_dir_only(host, tmp_path):
    host.write_atomic("/var/lib/labgrid/b.yaml", "g:\n  R: {password: x}\n")
    written = tmp_path / "var/lib/labgrid/b.yaml"
    assert written.read_text() == "g:\n  R: {password: x}\n"
    assert stat.S_IMODE(written.stat().st_mode) == 0o600  # unredacted secrets
    assert host.read("/var/lib/labgrid/b.yaml") == written.read_text()
    assert sorted(p.name for p in written.parent.iterdir()) == ["b.yaml"]  # no temp left
    for bad in ("/etc/labgrid/exporter.yaml", "/var/lib/labgrid/../x.yaml", "/var/lib/labgridx"):
        with pytest.raises(PermissionError):
            host.write_atomic(bad, "x")
    assert not (tmp_path / "etc").exists()


def test_read_missing_is_none_and_move_missing_raises(host, tmp_path):
    assert host.read("/var/lib/labgrid/nope.yaml") is None
    with pytest.raises(FileNotFoundError):
        host.move("/var/lib/labgrid/nope.yaml", "/var/lib/labgrid/nope.yaml.stopped")
    host.write_atomic("/var/lib/labgrid/b.yaml", "x")
    host.move("/var/lib/labgrid/b.yaml", "/var/lib/labgrid/b.yaml.stopped")
    assert (tmp_path / "var/lib/labgrid/b.yaml.stopped").read_text() == "x"
    with pytest.raises(PermissionError):
        host.move("/var/lib/labgrid/b.yaml.stopped", "/etc/labgrid/b.yaml")


def test_write_hand_file_goes_through_the_helper(host, system, tmp_path):
    host.write_hand_file("/etc/labgrid/exporter.yaml", "vpk180: {}\n")
    assert system.calls == [["sudo", "-n", HELPER, "/etc/labgrid/exporter.yaml"]]
    assert system.inputs == [("/etc/labgrid/exporter.yaml", "vpk180: {}\n")]
    assert (tmp_path / "etc/labgrid/exporter.yaml").read_text() == "vpk180: {}\n"


def test_write_hand_file_failure_raises_without_the_text(host, system):
    system.fail.add(("helper", "/etc/labgrid/exporter.yaml"))
    with pytest.raises(RuntimeError) as e:
        host.write_hand_file("/etc/labgrid/exporter.yaml", "password: hunter2\n")
    assert "hunter2" not in str(e.value)


def test_host_exporter_restart_and_stop(host, system):
    assert host.restart_host_exporter(HAND_UNIT) is True
    assert system.sudo_calls() == [
        ["sudo", "-n", "systemctl", "enable", HAND_UNIT],
        ["sudo", "-n", "systemctl", "restart", HAND_UNIT],
    ]
    system.calls.clear()
    assert host.stop_host_exporter(HAND_UNIT) is True
    assert system.sudo_calls() == [
        ["sudo", "-n", "systemctl", "stop", HAND_UNIT],
        ["sudo", "-n", "systemctl", "disable", HAND_UNIT],
    ]
    system.fail.add(("restart", HAND_UNIT))
    assert host.restart_host_exporter(HAND_UNIT) is False


def test_active_since_restart(host, system):
    # not restarted by this run: nothing to compare
    assert host.active_since_restart(HAND_UNIT) is True
    assert host.active_since_restart(None) is True
    host.systemctl("restart", UNIT)
    assert host.active_since_restart(UNIT) is True
    system.lag.add(HAND_UNIT)
    host.restart_host_exporter(HAND_UNIT)  # the unit still shows its old ActiveEnter time
    assert host.active_since_restart(HAND_UNIT) is False
    host.systemctl("stop", UNIT)
    assert host.active_since_restart(UNIT) is False


# --- the coordinator adapter -----------------------------------------------------------------


class FakeApi:
    """The coordinator REST helpers the adapter calls, over an in-memory coordinator."""

    def __init__(self, places=None, resources=None):
        self.places = copy.deepcopy(places or {})
        self.resources = list(resources or [])
        self.calls = []
        self.held = set()

    def install(self, monkeypatch):
        c = hostops.coordinator
        monkeypatch.setattr(c, "get_place", self.get_place)
        monkeypatch.setattr(c, "acquire_place", self.acquire_place)
        monkeypatch.setattr(c, "release_place", self.release_place)
        monkeypatch.setattr(c, "create_place", self.create_place)
        monkeypatch.setattr(c, "add_match", self.add_match)
        monkeypatch.setattr(c, "delete_match", self.delete_match)
        monkeypatch.setattr(c, "set_place_tags", self.set_place_tags)
        monkeypatch.setattr(c, "list_resources", self.list_resources)

    def get_place(self, api, name, timeout=15.0):
        self.calls.append(("get_place", name))
        return copy.deepcopy(self.places.get(name))

    def acquire_place(self, api, cookie, name, timeout=15.0):
        self.calls.append(("acquire", name, cookie))
        if name in self.held:
            return False
        self.held.add(name)
        return True

    def release_place(self, api, cookie, name, timeout=15.0):
        self.calls.append(("release", name, cookie))

    def create_place(self, api, cookie, name, timeout=15.0):
        self.calls.append(("create", name))

    def add_match(self, api, cookie, name, pattern, rename=None, timeout=15.0):
        self.calls.append(("add_match", name, pattern, rename))

    def delete_match(self, api, cookie, name, pattern, rename=None, timeout=15.0):
        self.calls.append(("delete_match", name, pattern, rename))

    def set_place_tags(self, api, cookie, name, tags, timeout=15.0):
        self.calls.append(("set_tags", name, dict(tags)))

    def list_resources(self, api, timeout=15.0):
        self.calls.append(("list_resources",))
        if callable(self.resources):
            return self.resources()
        return copy.deepcopy(self.resources)


def res(exporter, group, cls, avail=True):
    return {"exporter": exporter, "group": group, "cls": cls, "name": cls, "avail": avail}


class Clock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def adapter(fresh=lambda exporter: True, clock=None):
    clock = clock or Clock()
    return RestCoordinatorOps(
        "coord:8000", "lg_session=c", fresh=fresh, sleep=clock.sleep, clock=clock, poll=2.0
    )


def test_adapter_passes_the_cookie(monkeypatch):
    api = FakeApi({"b": {"name": "b", "matches": [], "tags": {}}})
    api.install(monkeypatch)
    coord = adapter()
    assert coord.get_place("b")["name"] == "b"
    assert coord.acquire("b") is True and coord.acquire("b") is False
    coord.release("b")
    coord.create_place("c")
    assert ("acquire", "b", "lg_session=c") in api.calls
    assert ("release", "b", "lg_session=c") in api.calls
    assert ("create", "c") in api.calls


def test_set_matches_adds_first_then_removes_the_rest(monkeypatch):
    matches = [
        {"exporter": "lablp", "group": "tlab", "cls": "*", "name": None, "rename": None},
        {"exporter": "dut-b", "group": "G", "cls": "*", "name": None, "rename": "x"},
    ]
    api = FakeApi({"b": {"name": "b", "matches": matches, "tags": {}}})
    api.install(monkeypatch)
    adapter().set_matches("b", ["dut-b/G/*"])
    writes = [c for c in api.calls if c[0] in ("add_match", "delete_match")]
    assert writes == [
        ("add_match", "b", "dut-b/G/*", None),
        ("delete_match", "b", "lablp/tlab/*", None),
        ("delete_match", "b", "dut-b/G/*", "x"),
    ]


def test_set_matches_already_there_changes_nothing(monkeypatch):
    matches = [{"exporter": "dut-b", "group": "G", "cls": "*", "name": None}]
    api = FakeApi({"b": {"name": "b", "matches": matches, "tags": {}}})
    api.install(monkeypatch)
    adapter().set_matches("b", ["dut-b/G/*"])
    assert [c for c in api.calls if c[0] in ("add_match", "delete_match")] == []


def test_set_matches_unknown_place_raises(monkeypatch):
    FakeApi().install(monkeypatch)
    with pytest.raises(RuntimeError):
        adapter().set_matches("b", ["dut-b/G/*"])


def test_set_tags_makes_the_tags_exactly_these(monkeypatch):
    api = FakeApi({"b": {"name": "b", "matches": [], "tags": {"old": "1", "carrier": "x"}}})
    api.install(monkeypatch)
    adapter().set_tags("b", {"carrier": "zcu102"})
    assert ("set_tags", "b", {"old": "", "carrier": "zcu102"}) in api.calls


def test_resources_ready_when_all_listed_and_available(monkeypatch):
    api = FakeApi(resources=[res("dut-b", "G", "A"), res("dut-b", "G", "B"), res("x", "G", "C")])
    api.install(monkeypatch)
    assert adapter().resources_ready("dut-b", "G", timeout=60) is True


def test_resources_ready_waits_for_every_resource(monkeypatch):
    clock = Clock()
    api = FakeApi()
    api.resources = lambda: [res("dut-b", "G", "A"), res("dut-b", "G", "B", avail=clock.t >= 4)]
    api.install(monkeypatch)
    assert adapter(clock=clock).resources_ready("dut-b", "G", timeout=60) is True
    assert clock.t == 4


def test_resources_ready_none_listed_times_out(monkeypatch):
    clock = Clock()
    FakeApi(resources=[res("other", "G", "A")]).install(monkeypatch)
    assert adapter(clock=clock).resources_ready("dut-b", "G", timeout=10) is False
    assert 10 <= clock.t <= 12


def test_resources_ready_ignores_registrations_from_before_the_restart(monkeypatch):
    # R14: the resources are listed, but the unit has not been active since the restart
    clock = Clock()
    seen = []
    FakeApi(resources=[res("dut-b", "G", "A")]).install(monkeypatch)
    coord = adapter(fresh=lambda exporter: seen.append(exporter) or False, clock=clock)
    assert coord.resources_ready("dut-b", "G", timeout=6) is False
    assert seen and set(seen) == {"dut-b"}


def test_resources_ready_matches_glob_patterns(monkeypatch):
    FakeApi(resources=[res("lablp", "tlab", "A")]).install(monkeypatch)
    assert adapter().resources_ready("*", "tlab", timeout=1) is True


def test_resources_ready_survives_a_failed_read(monkeypatch):
    clock = Clock()
    api = FakeApi()

    def flaky():
        if clock.t < 2:
            raise OSError("refused")
        return [res("dut-b", "G", "A")]

    api.resources = flaky
    api.install(monkeypatch)
    assert adapter(clock=clock).resources_ready("dut-b", "G", timeout=60) is True


def test_apply_lock_is_exclusive_and_under_the_base_dir(host, tmp_path):
    with host.apply_lock() as first:
        assert first is True
        assert (tmp_path / "var/lib/labgrid/agent.lock").exists()
        other = SystemHostOps(str(tmp_path))
        with other.apply_lock() as second:
            assert second is False
    with SystemHostOps(str(tmp_path)).apply_lock() as again:
        assert again is True
    custom = SystemHostOps(str(tmp_path), base_dir="/srv/lg", lock_name="x.lock")
    with custom.apply_lock() as ok:
        assert ok and (tmp_path / "srv/lg/x.lock").exists()
