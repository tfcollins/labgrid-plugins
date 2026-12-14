import logging
import subprocess
from pathlib import Path

import pytest

from adi_lg_plugins.agent import deployed as deployed_mod
from adi_lg_plugins.agent.deployed import (
    DeployedConfig,
    config_for_place,
    find_deployed,
    selectable,
    systemctl_is_active,
)
from adi_lg_plugins.agent.redact import redact

ROOT = str(Path(__file__).parent / "fake_host")
MINI2 = str(Path(__file__).parent / "fake_host_mini2")


@pytest.fixture(scope="module")
def deployed():
    return find_deployed(ROOT, hostname="hostname")


def by_path(deployed, suffix):
    return next(d for d in deployed if d.path.endswith(suffix))


def test_find_deployed_names_exporters(deployed):
    # -n ${LG_EXPORTER_NAME} from EnvironmentFile=/etc/default/labgrid-exporter
    assert by_path(deployed, "/etc/labgrid/exporter.yaml").exporter == "lablp.local"
    assert by_path(deployed, "/.config/labgrid/exporter.yaml").exporter == "hostname"
    assert by_path(deployed, "/etc/labgrid/broken.yaml").exporter is None
    assert by_path(deployed, "/etc/labgrid/exporter.yaml").path.startswith("/etc/")


def test_find_deployed_redacts_secrets(deployed):
    assert "hunter2" not in repr(deployed)
    shared = by_path(deployed, "/etc/labgrid/exporter.yaml")
    assert shared.groups["vpk180"]["NetworkPowerPort"]["password"] == "<redacted>"
    assert shared.groups["tlab"]["HomeAssistantPowerPort"]["token"] == "<redacted>"


def test_env_placeholder_kept(deployed):
    shared = by_path(deployed, "/etc/labgrid/exporter.yaml")
    url = shared.groups["tlab"]["HomeAssistantPowerPort"]["url"]
    assert url == '{{ env["HOMEASSISTANT_URL"] }}'


def test_find_deployed_unrenderable(deployed):
    broken = by_path(deployed, "/etc/labgrid/broken.yaml")
    assert broken.error and broken.groups == {}
    assert len(deployed) == 3
    assert all(d.error is None for d in deployed if d is not broken)


def test_rendering_ignores_real_environment(monkeypatch):
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://real")
    shared = by_path(find_deployed(ROOT, hostname="h"), "/etc/labgrid/exporter.yaml")
    assert shared.groups["tlab"]["HomeAssistantPowerPort"]["url"].startswith("{{")


def _place(name, exporter, group):
    return {
        "name": name,
        "matches": [{"exporter": exporter, "group": group, "cls": "*", "name": None}],
    }


def test_config_for_place_shared_exporter(deployed):
    shared = by_path(deployed, "/etc/labgrid/exporter.yaml")
    assert config_for_place(_place("lablp", "lablp.local", "tlab"), deployed) == (shared, ["tlab"])
    assert config_for_place(_place("vpk180", "lablp.local", "vpk180"), deployed) == (
        shared,
        ["vpk180"],
    )
    assert config_for_place(_place("x", "lablp.local", "*"), deployed) == (
        shared,
        ["tlab", "vpk180"],
    )


def test_config_for_place_none_when_other_exporter(deployed):
    assert config_for_place(_place("nemo", "nemo", "tlab"), deployed) is None
    assert config_for_place(_place("lablp", "lablp.local", "nogroup"), deployed) is None
    assert config_for_place(_place("lablp", "lablp", "tlab"), deployed) is None  # not the hostname
    assert config_for_place({"name": "empty", "matches": []}, deployed) is None
    assert config_for_place({"name": "empty"}, []) is None


def test_redact_does_not_mutate_and_recurses():
    src = {"a": [{"api-key": "x", "ok": 1}], "Password": "p"}
    out = redact(src)
    assert out == {"a": [{"api-key": "<redacted>", "ok": 1}], "Password": "<redacted>"}
    assert src["Password"] == "p" and src["a"][0]["api-key"] == "x"


def test_deployed_config_is_frozen():
    with pytest.raises(AttributeError):
        DeployedConfig("/p", None, {}).path = "x"


def _tree(tmp_path, unit_text, config="g:\n  R: {}\n", cfg_name="e.yaml"):
    (tmp_path / "etc/labgrid").mkdir(parents=True)
    (tmp_path / "etc/systemd/system").mkdir(parents=True)
    (tmp_path / "etc/labgrid" / cfg_name).write_text(config)
    (tmp_path / "etc/systemd/system/labgrid-exporter.service").write_text(unit_text)
    return str(tmp_path)


def test_error_carries_no_secret(tmp_path):
    root = _tree(tmp_path, "", "g:\n  R:\n    password: ab: hunter2\n")
    (tmp_path / "etc/labgrid/j.yaml").write_text("g:\n  R:\n    x: {{ hunter2 | nosuchfilter }}\n")
    (tmp_path / "etc/labgrid/k.yaml").write_text("g:\n  R:\n    x: {% if hunter2 %}\n")
    (tmp_path / "etc/labgrid/a.yaml").write_text("g:\n  R:\n    password: *hunter2\n")
    (tmp_path / "etc/labgrid/t.yaml").write_text("g:\n  R:\n    password: !hunter2 x\n")
    got = find_deployed(root, hostname="h")
    assert len(got) == 5
    assert all(d.error for d in got)
    assert "hunter2" not in repr(got)


def test_sandbox_blocks_traversal(tmp_path):
    marker = tmp_path / "pwned"
    cfg = "g:\n  R:\n    x: \"{{ ''.__class__.__mro__[1].__subclasses__() }}\"\n"
    cfg += f"    y: \"{{{{ cycler.__init__.__globals__.os.system('touch {marker}') }}}}\"\n"
    root = _tree(tmp_path, "", cfg)
    (d,) = find_deployed(root, hostname="h")
    assert d.error and d.groups == {}
    assert not marker.exists()


@pytest.mark.parametrize(
    "unit,name",
    [
        ("ExecStart=/bin/labgrid-exporter --name=xx /etc/labgrid/e.yaml", "xx"),
        ("ExecStart=/bin/labgrid-exporter --name xx /etc/labgrid/e.yaml", "xx"),
        ('ExecStart=/bin/sh -c "labgrid-exporter -n xx /etc/labgrid/e.yaml"', "xx"),
        ("ExecStart=/bin/labgrid-exporter --config=/etc/labgrid/e.yaml", "h"),
        ("ExecStart=/bin/labgrid-exporter -n xx\nEnvironment=C=/etc/labgrid/e.yaml", "xx"),
    ],
)
def test_unit_forms(tmp_path, unit, name):
    root = _tree(tmp_path, "[Service]\n" + unit + "\n")
    (d,) = find_deployed(root, hostname="h")
    assert (d.path, d.exporter) == ("/etc/labgrid/e.yaml", name)


@pytest.mark.parametrize(
    "unit",
    [
        "ExecStart=/usr/bin/nice -n 10 /bin/labgrid-exporter /etc/labgrid/e.yaml",
        "ExecStart=/usr/bin/nice -n10 /bin/labgrid-exporter -c c:1 /etc/labgrid/e.yaml",
        "ExecStartPre=/bin/echo -n x\nExecStart=/bin/labgrid-exporter /etc/labgrid/e.yaml",
        "ExecStart=/opt/labgrid-exporter/bin/run -n zz /etc/labgrid/e.yaml",
    ],
)
def test_name_only_after_the_program(tmp_path, unit):
    # M9: -n before labgrid-exporter (nice), on another line, or after a directory
    # that is merely called labgrid-exporter is not the exporter name
    root = _tree(tmp_path, "[Service]\n" + unit + "\n")
    (d,) = find_deployed(root, hostname="h")
    assert d.exporter == "h"


@pytest.mark.parametrize(
    "arg,name", [("-n %H-hdl-builder", "h.lan-hdl-builder"), ("--name=%l", "h"), ("-n %i", None)]
)
def test_host_specifiers(tmp_path, arg, name):
    root = _tree(
        tmp_path, f"[Service]\nExecStart=/bin/labgrid-exporter {arg} /etc/labgrid/e.yaml\n"
    )
    (d,) = find_deployed(root, hostname="h.lan")
    assert d.exporter == name


def test_template_specifier_name_is_unknown(tmp_path):
    root = _tree(tmp_path, "[Service]\nExecStart=/bin/labgrid-exporter -n %i /etc/labgrid/e.yaml\n")
    (d,) = find_deployed(root, hostname="h")
    assert d.exporter is None


def _env_tree(tmp_path, unit_lines, env_text=None):
    root = _tree(tmp_path, "[Service]\n" + "\n".join(unit_lines) + "\n")
    if env_text is not None:
        (tmp_path / "etc/default").mkdir(parents=True, exist_ok=True)
        (tmp_path / "etc/default/lg").write_text(env_text)
    return root


@pytest.mark.parametrize(
    "lines,env,name",
    [
        # ${VAR} and $VAR, quoted values, comments, a missing optional (-) file
        (
            [
                "EnvironmentFile=-/etc/default/missing",
                "EnvironmentFile=/etc/default/lg",
                "ExecStart=/v/bin/labgrid-exporter -n ${N} $EXTRA ${Y}",
            ],
            "# c\n\nN='a.local'\nEXTRA=--hostname a.local\nY=\"/etc/labgrid/e.yaml\"\n",
            "a.local",
        ),
        (
            ["EnvironmentFile=/etc/default/lg", "ExecStart=/v/bin/labgrid-exporter -n $N ${Y}"],
            "N=b\nY=/etc/labgrid/e.yaml\n",
            "b",
        ),
        # Environment= then EnvironmentFile= (the file wins, as in systemd)
        (
            [
                'Environment="N=fromunit" Y=/etc/labgrid/e.yaml',
                "EnvironmentFile=/etc/default/lg",
                "ExecStart=/v/bin/labgrid-exporter --name=${N} ${Y}",
            ],
            "N=fromfile\n",
            "fromfile",
        ),
        # every file read, the variable unset: systemd passes "", labgrid uses the hostname
        (
            [
                "EnvironmentFile=/etc/default/lg",
                "ExecStart=/v/bin/labgrid-exporter -n ${N} /etc/labgrid/e.yaml",
            ],
            "OTHER=1\n",
            "h",
        ),
        # a required env file that is missing: the name cannot be known
        (
            [
                "EnvironmentFile=/etc/default/nope",
                "ExecStart=/v/bin/labgrid-exporter -n ${N} /etc/labgrid/e.yaml",
            ],
            None,
            None,
        ),
    ],
)
def test_environment_file_expansion(tmp_path, lines, env, name):
    root = _env_tree(tmp_path, lines, env)
    (d,) = find_deployed(root, hostname="h")
    assert (d.path, d.exporter) == ("/etc/labgrid/e.yaml", name)


def test_unreadable_environment_file_leaves_name_unknown(tmp_path, monkeypatch):
    root = _env_tree(
        tmp_path,
        [
            "EnvironmentFile=/etc/default/lg",
            "ExecStart=/v/bin/labgrid-exporter -n ${N} /etc/labgrid/e.yaml",
        ],
        "N=x\n",
    )
    real_open = open

    def guarded(path, *a, **k):
        if str(path).endswith("/etc/default/lg"):
            raise PermissionError(13, "denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", guarded)
    problems = []
    (d,) = find_deployed(root, hostname="h", problems=problems)
    assert d.exporter is None
    assert problems == [
        "/etc/systemd/system/labgrid-exporter.service: exporter name or config not known: "
        "EnvironmentFile /etc/default/lg is not readable (PermissionError)"
    ]


def test_environment_file_values_never_leave(caplog):
    caplog.set_level(logging.DEBUG)
    problems = []
    got = find_deployed(ROOT, hostname="h", problems=problems)
    assert problems == []
    assert "envsecret42" not in repr(got)
    assert "envsecret42" not in caplog.text
    assert "lablp.local" in repr(got)  # only the resulting exporter name


def test_default_hostname_is_unshortened(monkeypatch):
    # I2: a unit without -n is named like labgrid does it, gethostname() as is
    monkeypatch.setattr(deployed_mod.socket, "gethostname", lambda: "mini2.lan")
    user_cfg = by_path(find_deployed(ROOT), "/.config/labgrid/exporter.yaml")
    assert user_cfg.exporter == "mini2.lan"


# --- H2: which unit is running -------------------------------------------------------


def test_mini2_prefers_the_active_user_unit():
    calls = []

    def is_active(unit, user_home):
        calls.append((unit, user_home))
        return user_home is not None  # the system unit is inactive, the user unit runs

    got = find_deployed(MINI2, hostname="mini2", is_active=is_active)
    stale = by_path(got, "/etc/labgrid/exporter.yaml")
    live = by_path(got, "/home/u/.config/labgrid/exporter.yaml")
    assert stale.exporter == live.exporter == "mini2"
    assert (stale.active, live.active) == (False, True)
    assert sorted(calls) == [
        ("labgrid-exporter-mini2.service", "/home/u"),
        ("labgrid-exporter.service", None),
    ]
    assert selectable(got) == [live]
    place = {"name": "mini2", "matches": [{"exporter": "mini2", "group": "mini2"}]}
    assert config_for_place(place, selectable(got)) == (live, ["mini2"])


def test_activity_unknown_keeps_every_claim():
    got = find_deployed(MINI2, hostname="mini2")  # root set: activity is unknown
    assert all(d.active is None for d in got)
    assert selectable(got) == got


def test_selectable_rules():
    def cfg(path, name, active):
        return DeployedConfig(path, name, {}, None, active)

    a, b = cfg("/a.yaml", "x", False), cfg("/b.yaml", "x", None)
    lone = cfg("/c.yaml", "y", False)
    unnamed = cfg("/d.yaml", None, False)
    # a known-inactive claim loses to an unknown one; a lone inactive config stays
    assert selectable([a, b, lone, unnamed]) == [b, lone, unnamed]
    both_off = [cfg("/a.yaml", "x", False), cfg("/b.yaml", "x", False)]
    assert selectable(both_off) == both_off


class _Run:
    def __init__(self, stdout="", returncode=0, exc=None):
        self.stdout, self.returncode, self.exc = stdout, returncode, exc
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.exc:
            raise self.exc
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, "")


def test_systemctl_is_active_system_unit(monkeypatch):
    run = _Run("active\n")
    monkeypatch.setattr(deployed_mod.subprocess, "run", run)
    assert systemctl_is_active("labgrid-exporter.service", None) is True
    assert run.calls[0][0] == ["systemctl", "is-active", "labgrid-exporter.service"]
    run = _Run("inactive\n", returncode=3)
    monkeypatch.setattr(deployed_mod.subprocess, "run", run)
    assert systemctl_is_active("labgrid-exporter.service", None) is False


def test_systemctl_is_active_user_unit_of_running_user(monkeypatch, tmp_path):
    monkeypatch.setattr(
        deployed_mod.pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": str(tmp_path)})
    )
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    run = _Run("failed\n", returncode=3)
    monkeypatch.setattr(deployed_mod.subprocess, "run", run)
    assert systemctl_is_active("lg.service", str(tmp_path)) is False
    cmd, kw = run.calls[0]
    assert cmd == ["systemctl", "--user", "is-active", "lg.service"]
    assert kw["env"]["XDG_RUNTIME_DIR"].startswith("/run/user/")


def test_systemctl_is_active_other_user_is_not_asked(monkeypatch, tmp_path):
    monkeypatch.setattr(
        deployed_mod.pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": str(tmp_path)})
    )
    run = _Run("active\n")
    monkeypatch.setattr(deployed_mod.subprocess, "run", run)
    assert systemctl_is_active("lg.service", "/home/someone-else") is None
    assert systemctl_is_active("lg@.service", None) is None  # a template
    assert run.calls == []


@pytest.mark.parametrize(
    "run",
    [
        _Run(""),  # e.g. "Failed to connect to bus" goes to stderr
        _Run("unknown\n", returncode=4),
        _Run(exc=FileNotFoundError("systemctl")),
        _Run(exc=subprocess.TimeoutExpired("systemctl", 10)),
    ],
)
def test_systemctl_is_active_unknown(monkeypatch, run):
    monkeypatch.setattr(deployed_mod.subprocess, "run", run)
    assert systemctl_is_active("labgrid-exporter.service", None) is None


MINI2_YAML = """
tlab:
  location: bench
  NetworkService: {address: 10.0.0.5, username: root}
  RawSerialPort: {port: /dev/ttyUSB0}
  USBSDMuxDevice: {match: {ID_PATH: pci-0}}
  MassStorageDevice: {path: /dev/sdz}
  KuiperRelease: {release_version: 2023_R2_P1}
  VesyncOutlet: {outlet_names: x, username: u, password: hunter2}
  XilinxDeviceJTAG: {}
  XilinxVivadoTool: {}
"""
VPK180_YAML = """
vpk180:
  location: rack
  HomeAssistantOutlet: {url: http://ha, entity: switch.x}
  sc-port:
    cls: NetworkService
    address: 10.0.0.6
    username: root
  target-port:
    cls: NetworkService
    address: 10.0.0.7
    username: root
  skipped:
"""


def _cfg(tmp_path, text):
    (tmp_path / "etc/labgrid").mkdir(parents=True)
    (tmp_path / "etc/labgrid/exporter.yaml").write_text(text)
    [cfg] = find_deployed(str(tmp_path), hostname="h")
    return cfg


def test_location_is_not_a_resource_class(tmp_path):
    cfg = _cfg(tmp_path, MINI2_YAML)
    assert sorted(cfg.groups["tlab"]) == [
        "KuiperRelease",
        "MassStorageDevice",
        "NetworkService",
        "RawSerialPort",
        "USBSDMuxDevice",
        "VesyncOutlet",
        "XilinxDeviceJTAG",
        "XilinxVivadoTool",
    ]
    assert cfg.groups["tlab"]["VesyncOutlet"]["password"] == "<redacted>"


def test_named_resources_are_keyed_by_cls(tmp_path):
    g = _cfg(tmp_path, VPK180_YAML).groups["vpk180"]
    assert "location" not in g and "skipped" not in g  # None entries are skipped, as labgrid does
    # first of the two NetworkServices takes the class key, minus ``cls``
    assert g["NetworkService"] == {"address": "10.0.0.6", "username": "root"}
    # the second is kept under its own name with ``cls`` so it is not lost
    assert g["target-port"] == {"cls": "NetworkService", "address": "10.0.0.7", "username": "root"}
    assert sorted(g) == ["HomeAssistantOutlet", "NetworkService", "target-port"]


def test_named_resources_keep_both_in_comparison(tmp_path):
    from adi_lg_plugins.agent.checks import _by_class
    from adi_lg_plugins.agent.propose import _resources

    cfg = _cfg(tmp_path, VPK180_YAML)
    by_class = _by_class(cfg.groups["vpk180"])
    assert sorted(p["address"] for p in by_class["NetworkService"]) == ["10.0.0.6", "10.0.0.7"]
    assert set(_resources(cfg, ["vpk180"])) == {"HomeAssistantOutlet", "NetworkService"}


# --- R11: the unit that runs a config ----------------------------------------------------------


def test_unit_names_the_unit_that_runs_the_config():
    got = find_deployed(MINI2, hostname="mini2", is_active=lambda unit, home: home is not None)
    assert by_path(got, "/etc/labgrid/exporter.yaml").unit == "labgrid-exporter.service"
    assert by_path(got, "/home/u/.config/labgrid/exporter.yaml").unit == (
        "labgrid-exporter-mini2.service"
    )


def test_unit_is_none_without_a_unit():
    assert DeployedConfig("/p", None, {}).unit is None
    unnamed = [d for d in find_deployed(ROOT) if d.exporter is None]
    assert unnamed and all(d.unit is None for d in unnamed)


# --- R16: per-board generated configs and the template unit -----------------------------------

TEMPLATE_UNIT = """\
[Service]
User=u
EnvironmentFile=/etc/default/labgrid-exporter
ExecStart=/opt/venv/bin/labgrid-exporter -c ${LG_COORDINATOR} -n dut-%i /var/lib/labgrid/%i.yaml
"""


def _managed_tree(tmp_path):
    root = _tree(
        tmp_path, "[Service]\nExecStart=/bin/labgrid-exporter -n host /etc/labgrid/e.yaml\n"
    )
    (tmp_path / "etc/default").mkdir(parents=True)
    (tmp_path / "etc/default/labgrid-exporter").write_text("LG_COORDINATOR=c:1\n")
    (tmp_path / "etc/systemd/system/labgrid-exporter@.service").write_text(TEMPLATE_UNIT)
    gen = tmp_path / "var/lib/labgrid"
    gen.mkdir(parents=True)
    (gen / "b1.yaml").write_text("## Generated\nZCU102_AD9081:\n  R:\n    password: hunter2\n")
    (gen / "b1.yaml.prev").write_text("OLD:\n  R: {}\n")
    (gen / "b1.handmade.yaml").write_text("# match: host/tlab/*\ntlab:\n  R: {}\n")
    (gen / "agent-state.json").write_text("{}")
    return root


def test_generated_configs_are_found_with_their_unit(tmp_path):
    root = _managed_tree(tmp_path)
    seen = []
    problems = []
    got = find_deployed(
        root,
        hostname="h",
        is_active=lambda unit, home: seen.append((unit, home)) or True,
        problems=problems,
    )
    assert problems == []  # the template unit is not an unknown exporter
    paths = sorted(d.path for d in got)
    assert paths == ["/etc/labgrid/e.yaml", "/var/lib/labgrid/b1.yaml"]
    gen = by_path(got, "/var/lib/labgrid/b1.yaml")
    assert (gen.exporter, gen.unit, gen.active, gen.user_unit) == (
        "dut-b1",
        "labgrid-exporter@b1.service",
        True,
        False,
    )
    assert list(gen.groups) == ["ZCU102_AD9081"]
    assert "hunter2" not in repr(gen)
    assert ("labgrid-exporter@b1.service", None) in seen
    assert not any("@." in unit for unit, _ in seen)


def test_generated_config_places_resolve(tmp_path):
    got = find_deployed(_managed_tree(tmp_path), hostname="h")
    place = {"name": "b1", "matches": [{"exporter": "dut-b1", "group": "ZCU102_AD9081"}]}
    cfg, groups = config_for_place(place, got)
    assert cfg.path == "/var/lib/labgrid/b1.yaml" and groups == ["ZCU102_AD9081"]


def test_user_unit_is_marked():
    got = find_deployed(MINI2, hostname="mini2", is_active=lambda unit, home: home is not None)
    assert by_path(got, "/home/u/.config/labgrid/exporter.yaml").user_unit is True
    assert by_path(got, "/etc/labgrid/exporter.yaml").user_unit is False
