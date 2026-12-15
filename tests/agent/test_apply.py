import collections
import copy
import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from adi_lg_plugins.agent import apply
from adi_lg_plugins.agent.render import expected_tags, render_spec

GOLDEN = Path(__file__).parent / "board_spec_v1.json"
CONFIGS = Path(__file__).resolve().parents[2] / "exporter_configs"
NOW = datetime(2026, 12, 14, 12, 30, 5, tzinfo=timezone.utc)
BOARD = "b"
PATH = "/var/lib/labgrid/b.yaml"
PREV = "/var/lib/labgrid/b.yaml.prev"
UNIT = "labgrid-exporter@b.service"


class FakeHost:
    def __init__(self, files=None, active=None):
        self.files = dict(files or {})
        self.active = dict(active or {})
        self.calls = []
        self.systemctl_ok = True
        self.host_exporter_ok = True
        self.enabled = {}  # unit -> enabled, for the host exporter unit
        self.raise_on = {}  # method name -> exception

    def _call(self, *call):
        self.calls.append(call)
        exc = self.raise_on.get(call[0])
        if exc is not None:
            raise exc

    def read(self, path):
        self._call("read", path)
        return self.files.get(path)

    def write_atomic(self, path, text):
        self._call("write_atomic", path)
        self.files[path] = text

    def move(self, src, dst):
        self._call("move", src, dst)
        if src not in self.files:
            raise FileNotFoundError(src)  # as os.rename does
        self.files[dst] = self.files.pop(src)

    def systemctl(self, action, unit):
        self._call("systemctl", action, unit)
        if not self.systemctl_ok:
            return False
        if action in ("start", "restart"):
            self.active[unit] = True
        elif action == "stop":
            self.active[unit] = False
        return True

    def unit_active(self, unit):
        self._call("unit_active", unit)
        return self.active.get(unit, False)

    def write_hand_file(self, path, text):
        self._call("write_hand_file", path)
        self.files[path] = text

    def restart_host_exporter(self, unit):
        self._call("restart_host_exporter", unit)
        if not self.host_exporter_ok:
            return False
        self.active[unit] = True
        self.enabled[unit] = True
        return True

    def stop_host_exporter(self, unit):
        self._call("stop_host_exporter", unit)
        if not self.host_exporter_ok:
            return False
        self.active[unit] = False
        self.enabled[unit] = False
        return True

    def changes(self):
        """Calls that change the host."""
        return [c for c in self.calls if c[0] in self.CHANGES]

    CHANGES = (
        "write_atomic",
        "move",
        "systemctl",
        "write_hand_file",
        "restart_host_exporter",
        "stop_host_exporter",
    )


class FakeCoord:
    def __init__(self, places=None):
        self.places = copy.deepcopy(places or {})
        self.calls = []
        self.acquire_ok = True
        self.refuse = set()  # place names whose acquire answers 409
        self.ready = True
        self.not_ready = set()  # (exporter, group) pairs that never show their resources
        self.raise_on = {}

    def _call(self, *call):
        self.calls.append(call)
        exc = self.raise_on.get(call[0])
        if exc is not None:
            raise exc

    def get_place(self, name):
        self._call("get_place", name)
        return copy.deepcopy(self.places.get(name))

    def acquire(self, name):
        self._call("acquire", name)
        if not self.acquire_ok or name in self.refuse:
            return False
        self.places[name]["acquired"] = "agent"
        return True

    def release(self, name):
        self._call("release", name)
        self.places[name]["acquired"] = None

    def create_place(self, name):
        self._call("create_place", name)
        self.places[name] = {"name": name, "acquired": None, "matches": [], "tags": {}}

    def set_matches(self, name, patterns):
        self._call("set_matches", name, list(patterns))
        self.places[name]["matches"] = list(patterns)

    def set_tags(self, name, tags):
        self._call("set_tags", name, dict(tags))
        self.places[name]["tags"] = dict(tags)

    def resources_ready(self, exporter, group, timeout):
        self._call("resources_ready", exporter, group, timeout)
        return self.ready and (exporter, group) not in self.not_ready

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def spec():
    return json.loads(GOLDEN.read_text())


def make_body(spec, password=None):
    groups = render_spec(spec, None, CONFIGS, redact=False)
    if password is not None:
        groups["ZCU102_AD9081"]["NetworkService"]["password"] = password
    return yaml.safe_dump(groups, sort_keys=False)


def existing_place():
    return {
        BOARD: {
            "name": BOARD,
            "acquired": None,
            "matches": ["dut-b/ZCU102_AD9081/*"],
            "tags": {},
        }
    }


def deployed(spec, body, tmp_path):
    """A board whose current ``body`` is written, running and recorded as applied."""
    text = apply.render_file(BOARD, spec["hash"], body, NOW)
    host = FakeHost(files={PATH: text}, active={UNIT: True})
    state = apply.AgentState(tmp_path / "agent-state.json")
    state.record_applied(BOARD, apply.body_hash(body))
    return host, state


def run(spec, body, state, host, coord, wait=60.0):
    return apply.apply_board(
        BOARD, spec, body, state=state, host=host, coord=coord, now=NOW, wait=wait
    )


# --- file format, hash, state, payload -------------------------------------------------------


def test_render_file_header_and_body_roundtrip(spec):
    body = make_body(spec)
    text = apply.render_file(BOARD, spec["hash"], body, NOW)
    lines = text.splitlines()
    assert lines[0] == (
        "## Generated by adi-lg agent from NetBox device b. Do not edit: the agent overwrites it."
    )
    assert lines[1] == f"## spec {spec['hash']}"
    assert lines[2] == f"## rendered {apply.body_hash(body)} at 2026-12-14T12:30:05Z"
    assert apply.HEADER_LINES == 3
    assert apply.file_body(text) == body


def test_generated_file_loads_in_labgrid_exporter(spec, tmp_path):
    """labgrid's own exporter-config loader (Jinja, ``#`` line statements) reads the file."""
    from labgrid.remote.config import ResourceConfig

    body = make_body(spec)
    path = tmp_path / "b.yaml"
    path.write_text(apply.render_file(BOARD, spec["hash"], body, NOW))
    env = {"HOMEASSISTANT_URL": "http://ha.test:8123", "HOMEASSISTANT_TOKEN": "t"}
    env = collections.defaultdict(lambda: "x", env)
    # the same template variables labgrid's exporter passes (labgrid/remote/exporter.py)
    template_env = {"env": env, "isolated": False, "hostname": "h", "name": "dut-b"}
    config = ResourceConfig(str(path), template_env)
    assert list(config.data) == ["ZCU102_AD9081"]
    assert set(config.data["ZCU102_AD9081"]) == set(yaml.safe_load(body)["ZCU102_AD9081"])
    assert "http://ha.test:8123" in str(config.data)


def test_body_hash_is_prefixed_sha256():
    assert apply.body_hash("x\n") == "sha256:" + hashlib.sha256(b"x\n").hexdigest()


def test_file_body_of_a_hand_file_is_unchanged():
    assert apply.file_body("tlab:\n  A: {}\n") == "tlab:\n  A: {}\n"


def test_state_roundtrip(tmp_path):
    path = tmp_path / "agent-state.json"
    state = apply.AgentState(path)
    assert state.applied("b") is None
    state.record_applied("b", "sha256:aa")
    state.record_failed("c", "sha256:bb")
    state.save()
    again = apply.AgentState.load(path)
    assert json.loads(path.read_text()) == {
        "b": {"applied": "sha256:aa", "failed": None, "switched": False},
        "c": {"applied": None, "failed": "sha256:bb", "switched": False},
    }
    assert again.applied("b") == "sha256:aa"
    assert again.failed("c") == "sha256:bb"


def test_state_missing_file_is_empty(tmp_path):
    state = apply.AgentState.load(tmp_path / "none.json")
    assert state.applied("b") is None and state.failed("b") is None


def test_payload_shape():
    r = apply.ApplyResult("b", "failed", "x" * 300, "sha256:aa")
    assert r.payload(NOW) == {
        "board": "b",
        "status": "failed",
        "message": "x" * 200,
        "applied_hash": "sha256:aa",
        "at": "2026-12-14T12:30:05Z",
    }


# --- apply_board -----------------------------------------------------------------------------


def test_unchanged_and_active_is_in_sync(spec, tmp_path):
    body = make_body(spec)
    host, state = deployed(spec, body, tmp_path)
    coord = FakeCoord(existing_place())
    result = run(spec, body, state, host, coord)
    assert result.status == "in_sync"
    assert result.applied_hash == apply.body_hash(body)
    assert host.changes() == []
    assert coord.calls == []


def test_new_board_creates_place_writes_starts_and_tags(spec, tmp_path):
    body = make_body(spec)
    host = FakeHost()
    coord = FakeCoord()
    state = apply.AgentState(tmp_path / "agent-state.json")
    result = run(spec, body, state, host, coord)
    assert result.status == "in_sync", result.message
    assert result.applied_hash == apply.body_hash(body)
    assert apply.file_body(host.files[PATH]) == body
    assert PREV not in host.files
    assert ("systemctl", "enable", UNIT) in host.calls
    assert ("systemctl", "start", UNIT) in host.calls
    assert host.calls.index(("systemctl", "enable", UNIT)) < host.calls.index(
        ("systemctl", "start", UNIT)
    )
    assert coord.names()[:2] == ["get_place", "create_place"]
    assert ("resources_ready", "dut-b", "ZCU102_AD9081", 60.0) in coord.calls
    assert coord.places[BOARD]["matches"] == ["dut-b/ZCU102_AD9081/*"]
    assert coord.places[BOARD]["tags"] == expected_tags(spec)
    assert coord.names()[-1] == "release"
    assert coord.places[BOARD]["acquired"] is None
    # applied hash is recorded and saved
    assert apply.AgentState.load(tmp_path / "agent-state.json").applied(BOARD) == (
        apply.body_hash(body)
    )


def test_changed_body_keeps_prev_and_restarts(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    old_text = host.files[PATH]
    coord = FakeCoord(existing_place())
    spec["target_ip"] = "10.0.0.158"
    new = make_body(spec)
    result = run(spec, new, state, host, coord)
    assert result.status == "in_sync", result.message
    assert host.files[PREV] == old_text
    assert apply.file_body(host.files[PATH]) == new
    assert ("systemctl", "restart", UNIT) in host.calls
    assert ("systemctl", "enable", UNIT) not in host.calls
    assert coord.names()[-1] == "release"


def test_acquired_place_is_pending(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    places = existing_place()
    places[BOARD]["acquired"] = "ci/runner"
    coord = FakeCoord(places)
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "pending"
    assert result.message == "waiting for b to be released"
    assert result.applied_hash == apply.body_hash(old)
    assert host.changes() == []
    assert coord.names() == ["get_place"]


def test_acquire_conflict_is_pending(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    coord = FakeCoord(existing_place())
    coord.acquire_ok = False  # 409: a CI job took it between the read and the acquire
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "pending"
    assert result.message == "waiting for b to be released"
    assert host.changes() == []
    assert "release" not in coord.names()
    assert state.applied(BOARD) == apply.body_hash(old)
    assert state.failed(BOARD) is None


def test_failed_restart_rolls_back_and_releases(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    old_text = host.files[PATH]
    coord = FakeCoord(existing_place())
    coord.ready = False  # the exporter never shows its resources
    new = make_body(spec, password="other")
    result = run(spec, new, state, host, coord)
    assert result.status == "failed"
    assert "resources" in result.message
    assert result.applied_hash == apply.body_hash(old)
    assert host.files[PATH] == old_text  # .prev put back
    assert [c for c in host.calls if c[0] == "systemctl"] == [
        ("systemctl", "restart", UNIT),
        ("systemctl", "restart", UNIT),
    ]
    assert "set_matches" not in coord.names()
    assert coord.names()[-1] == "release"
    assert state.failed(BOARD) == apply.body_hash(new)
    assert state.applied(BOARD) == apply.body_hash(old)


def test_systemctl_failure_rolls_back(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    old_text = host.files[PATH]
    host.systemctl_ok = False
    coord = FakeCoord(existing_place())
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    assert "restart" in result.message
    assert host.files[PATH] == old_text
    assert "resources_ready" not in coord.names()
    assert coord.names()[-1] == "release"


def test_rollback_restart_failure_is_reported(spec, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="adi_lg_plugins")  # others quiet it at import
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    old_text = host.files[PATH]
    host.systemctl_ok = False  # neither the apply restart nor the rollback restart works
    coord = FakeCoord(existing_place())
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    assert result.message == "exporter did not restart; rollback did not restart"
    assert "rollback restart failed" in caplog.text
    assert host.files[PATH] == old_text
    assert [c for c in host.calls if c[0] == "systemctl"] == [
        ("systemctl", "restart", UNIT),
        ("systemctl", "restart", UNIT),
    ]
    assert coord.names()[-1] == "release"
    assert coord.places[BOARD]["acquired"] is None


def test_rollback_exception_is_reported(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    coord = FakeCoord(existing_place())
    coord.ready = False
    real = host.systemctl
    calls = {"n": 0}

    def systemctl(action, unit):
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("s3cret")
        return real(action, unit)

    host.systemctl = systemctl
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.message.endswith("; rollback raised OSError")
    assert "s3cret" not in result.message
    assert coord.names()[-1] == "release"


def test_failed_new_board_stops_and_disables_unit(spec, tmp_path):
    body = make_body(spec)
    host = FakeHost()
    coord = FakeCoord()
    coord.ready = False
    state = apply.AgentState(tmp_path / "agent-state.json")
    result = run(spec, body, state, host, coord)
    assert result.status == "failed"
    assert result.applied_hash == ""
    assert ("systemctl", "stop", UNIT) in host.calls
    assert ("systemctl", "disable", UNIT) in host.calls
    assert coord.names()[-1] == "release"


@pytest.mark.parametrize(
    "where",
    [("host", "write_atomic"), ("coord", "resources_ready"), ("coord", "set_tags")],
)
def test_exception_mid_apply_still_releases(spec, tmp_path, caplog, where):
    caplog.set_level(logging.DEBUG, logger="adi_lg_plugins")
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    old_text = host.files[PATH]
    coord = FakeCoord(existing_place())
    secret = RuntimeError("could not apply password=s3cret")
    if where[0] == "coord":
        coord.raise_on[where[1]] = secret
    else:  # fail only the new file's write, not the .prev copy or the restore
        real = host.write_atomic

        def flaky(path, text):
            if path == PATH and "other" in text:
                raise secret
            return real(path, text)

        host.write_atomic = flaky
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    assert "RuntimeError" in result.message
    assert "s3cret" not in result.message
    assert "s3cret" not in caplog.text
    assert host.files[PATH] == old_text
    assert coord.names()[-1] == "release"
    assert coord.places[BOARD]["acquired"] is None


def test_exception_in_rollback_still_releases(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    coord = FakeCoord(existing_place())
    coord.ready = False
    host.systemctl_ok = True
    calls = {"n": 0}
    real = host.systemctl

    def systemctl(action, unit):
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("boom")
        return real(action, unit)

    host.systemctl = systemctl
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    assert coord.names()[-1] == "release"


def test_written_but_not_applied_rollback_keeps_prev(spec, tmp_path):
    """The agent died after writing the new file but before restarting; the retry fails."""
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    old_text = host.files[PATH]
    new = make_body(spec, password="other")
    host.files[PREV] = old_text
    host.files[PATH] = apply.render_file(BOARD, spec["hash"], new, NOW)
    coord = FakeCoord(existing_place())
    coord.ready = False  # and this time it fails: the rollback must restore the old config
    result = run(spec, new, state, host, coord)
    assert result.status == "failed"
    assert ("systemctl", "restart", UNIT) in host.calls
    assert host.files[PREV] == old_text  # not overwritten by the unapplied file
    assert host.files[PATH] == old_text


def test_written_but_not_applied_is_reapplied(spec, tmp_path):
    """The agent died after writing the new file but before restarting the exporter."""
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    new = make_body(spec, password="other")
    host.files[PATH] = apply.render_file(BOARD, spec["hash"], new, NOW)
    coord = FakeCoord(existing_place())
    result = run(spec, new, state, host, coord)
    assert result.status == "in_sync"
    assert ("systemctl", "restart", UNIT) in host.calls
    assert state.applied(BOARD) == apply.body_hash(new)


def test_inactive_unit_is_reapplied(spec, tmp_path):
    body = make_body(spec)
    host, state = deployed(spec, body, tmp_path)
    host.active[UNIT] = False
    coord = FakeCoord(existing_place())
    result = run(spec, body, state, host, coord)
    assert result.status == "in_sync"
    assert ("systemctl", "start", UNIT) in host.calls


def test_inactive_unit_failure_does_not_downgrade(spec, tmp_path):
    """In sync but stopped; restarting fails: the rollback keeps the applied config."""
    older = make_body(spec, password="older")
    body = make_body(spec)
    host, state = deployed(spec, body, tmp_path)
    applied_text = host.files[PATH]
    host.files[PREV] = apply.render_file(BOARD, spec["hash"], older, NOW)
    prev_text = host.files[PREV]
    host.active[UNIT] = False
    coord = FakeCoord(existing_place())
    coord.ready = False
    result = run(spec, body, state, host, coord)
    assert result.status == "failed"
    assert result.applied_hash == apply.body_hash(body)
    assert host.files[PATH] == applied_text
    assert host.files[PREV] == prev_text
    assert coord.names()[-1] == "release"


def test_failed_then_started_by_hand_is_in_sync(spec, tmp_path):
    body = make_body(spec)
    host, state = deployed(spec, body, tmp_path)
    state.record_failed(BOARD, apply.body_hash(body))
    coord = FakeCoord(existing_place())
    result = run(spec, body, state, host, coord)
    assert result.status == "in_sync"
    assert coord.calls == [] and host.changes() == []


def test_never_applied_board_failing_again_stops_and_disables(spec, tmp_path):
    host = FakeHost()
    coord = FakeCoord()
    coord.ready = False
    state = apply.AgentState(tmp_path / "agent-state.json")
    assert run(spec, make_body(spec), state, host, coord).status == "failed"
    host.calls.clear()
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    systemctl = [c for c in host.calls if c[0] == "systemctl"]
    assert ("systemctl", "restart", UNIT) not in systemctl
    assert systemctl[-2:] == [("systemctl", "stop", UNIT), ("systemctl", "disable", UNIT)]
    assert PREV not in host.files


def test_failure_before_writing_changes_nothing(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    real = host.write_atomic

    def flaky(path, text):
        if path == PREV:
            raise OSError("s3cret")
        return real(path, text)

    host.write_atomic = flaky
    coord = FakeCoord(existing_place())
    new = make_body(spec, password="other")
    result = run(spec, new, state, host, coord)
    # nothing changed: pending (retried next run), and the render is not recorded as failed
    assert (result.status, result.message) == (
        "pending",
        "saving the previous config failed (OSError)",
    )
    assert "s3cret" not in result.message
    assert result.applied_hash == apply.body_hash(old)
    assert [c for c in host.calls if c[0] == "systemctl"] == []
    assert coord.names()[-1] == "release"
    assert state.failed(BOARD) is None
    # the next run tries the same render again
    host.write_atomic = real
    assert run(spec, new, state, host, coord).status == "in_sync"


def test_hand_edited_file_is_reapplied(spec, tmp_path):
    body = make_body(spec)
    host, state = deployed(spec, body, tmp_path)
    host.files[PATH] = host.files[PATH].replace("115200", "9600")
    coord = FakeCoord(existing_place())
    result = run(spec, body, state, host, coord)
    assert result.status == "in_sync"
    assert apply.file_body(host.files[PATH]) == body
    assert "acquire" in coord.names()


def test_failed_hash_not_retried_until_body_changes(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    bad = make_body(spec, password="other")
    state.record_failed(BOARD, apply.body_hash(bad))
    coord = FakeCoord(existing_place())
    result = run(spec, bad, state, host, coord)
    assert result.status == "failed"
    assert result.applied_hash == apply.body_hash(old)
    assert host.changes() == []
    assert coord.calls == []
    # a different render is tried again
    good = make_body(spec, password="third")
    result = run(spec, good, state, host, coord)
    assert result.status == "in_sync"
    assert state.failed(BOARD) is None


def test_body_without_single_group_fails_without_changes(spec, tmp_path):
    host = FakeHost()
    coord = FakeCoord()
    state = apply.AgentState(tmp_path / "agent-state.json")
    body = "A:\n  X: {cls: X}\nB:\n  Y: {cls: Y}\n"
    result = run(spec, body, state, host, coord)
    assert result.status == "failed"
    assert host.changes() == [] and coord.calls == []


def test_coordinator_error_before_acquire_is_pending(spec, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="adi_lg_plugins")  # others quiet it at import
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    coord = FakeCoord(existing_place())
    coord.raise_on["get_place"] = ConnectionError("s3cret")
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "pending"
    assert "s3cret" not in result.message and "s3cret" not in caplog.text
    assert host.changes() == []
    assert state.failed(BOARD) is None


def test_change_log_names_only(spec, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="adi_lg_plugins")
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    coord = FakeCoord(existing_place())
    groups = render_spec(spec, None, CONFIGS, redact=False)
    group = groups["ZCU102_AD9081"]
    group["NetworkService"]["password"] = "s3cret"
    group["RawSerialPort"]["speed"] = 9600
    del group["KuiperRelease"]
    group["XilinxVivadoTool"] = {"cls": "XilinxVivadoTool", "version": "2025.1"}
    new = yaml.safe_dump(groups, sort_keys=False)
    result = run(spec, new, state, host, coord)
    assert result.status == "in_sync"
    assert "s3cret" not in caplog.text
    assert "analog" not in caplog.text  # the old password either
    assert "9600" not in caplog.text and "2025.1" not in caplog.text
    assert "NetworkService.password" in caplog.text
    assert "RawSerialPort.speed" in caplog.text
    assert "removed: KuiperRelease" in caplog.text
    assert "added: XilinxVivadoTool" in caplog.text


def test_change_summary_groups_keys_by_class():
    old = {"G": {"XilinxVivadoTool": {"cls": "XilinxVivadoTool", "version": "1", "xsdb_path": "a"}}}
    new = {"G": {"XilinxVivadoTool": {"cls": "XilinxVivadoTool", "version": "2", "xsdb_path": "b"}}}
    assert apply.change_summary(yaml.safe_dump(old), yaml.safe_dump(new)) == (
        "changed: XilinxVivadoTool.version, xsdb_path"
    )


# --- final review fixes ----------------------------------------------------------------------


def test_failed_apply_with_empty_state_keeps_the_running_generated_file(spec, tmp_path):
    """Nothing recorded as applied (Stop managing then Manage forgot it), the generated file
    runs: a failed apply puts that file back and restarts it, never stops the board."""
    old = make_body(spec)
    host, _ = deployed(spec, old, tmp_path)
    old_text = host.files[PATH]
    state = apply.AgentState(tmp_path / "agent-state.json")  # empty
    coord = FakeCoord(existing_place())
    coord.ready = False
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    assert host.files[PATH] == old_text
    assert host.files[PREV] == old_text
    assert [c for c in host.calls if c[0] == "systemctl"] == [
        ("systemctl", "restart", UNIT),
        ("systemctl", "restart", UNIT),
    ]
    assert host.active[UNIT] is True
    assert coord.names()[-1] == "release"


@pytest.mark.parametrize("hand_written, active", [(True, True), (False, False)])
def test_failed_apply_with_empty_state_stops_when_not_a_running_generated_file(
    spec, tmp_path, hand_written, active
):
    old = make_body(spec)
    text = old if hand_written else apply.render_file(BOARD, spec["hash"], old, NOW)
    host = FakeHost(files={PATH: text}, active={UNIT: active})
    state = apply.AgentState(tmp_path / "agent-state.json")
    coord = FakeCoord(existing_place())
    coord.ready = False
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    systemctl = [c for c in host.calls if c[0] == "systemctl"]
    assert systemctl[-2:] == [("systemctl", "stop", UNIT), ("systemctl", "disable", UNIT)]


def test_in_sync_clears_a_failed_hash(spec, tmp_path):
    """A applied, B fails, NetBox goes back to A: B is tried again when it comes back."""
    body_a = make_body(spec)
    body_b = make_body(spec, password="other")
    host, state = deployed(spec, body_a, tmp_path)
    state.record_failed(BOARD, apply.body_hash(body_b))
    coord = FakeCoord(existing_place())
    assert run(spec, body_a, state, host, coord).status == "in_sync"
    assert state.failed(BOARD) is None
    assert apply.AgentState.load(tmp_path / "agent-state.json").failed(BOARD) is None
    assert coord.calls == [] and host.changes() == []
    assert run(spec, body_b, state, host, coord).status == "in_sync"
    assert "acquire" in coord.names()


def test_failed_tags_put_the_match_and_tags_back(spec, tmp_path):
    old = make_body(spec)
    host, state = deployed(spec, old, tmp_path)
    places = existing_place()
    places[BOARD]["matches"] = ["dut-b/OLD_GROUP/*"]
    places[BOARD]["tags"] = {"board-location": "bench"}
    coord = FakeCoord(places)
    real = coord.set_tags
    seen = []

    def set_tags(name, tags):
        seen.append(dict(tags))
        if len(seen) == 1:
            raise RuntimeError("password=s3cret")
        return real(name, tags)

    coord.set_tags = set_tags
    result = run(spec, make_body(spec, password="other"), state, host, coord)
    assert result.status == "failed"
    assert result.message == "apply raised RuntimeError"
    assert coord.places[BOARD]["matches"] == ["dut-b/OLD_GROUP/*"]
    assert ("set_matches", BOARD, ["dut-b/OLD_GROUP/*"]) in coord.calls
    assert seen[-1] == {"board-location": "bench"}
    assert coord.places[BOARD]["tags"] == {"board-location": "bench"}
    assert coord.names()[-1] == "release"


def test_failed_match_on_a_new_place_clears_it_again(spec, tmp_path):
    host = FakeHost()
    coord = FakeCoord()
    state = apply.AgentState(tmp_path / "agent-state.json")
    real = coord.set_tags

    def set_tags(name, tags):
        if tags:
            raise RuntimeError("boom")
        return real(name, tags)

    coord.set_tags = set_tags
    result = run(spec, make_body(spec), state, host, coord)
    assert result.status == "failed"
    assert coord.places[BOARD]["matches"] == []
    assert coord.places[BOARD]["tags"] == {}
