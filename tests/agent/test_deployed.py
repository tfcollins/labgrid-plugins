from pathlib import Path

import pytest

from adi_lg_plugins.agent.deployed import DeployedConfig, config_for_place, find_deployed
from adi_lg_plugins.agent.redact import redact

ROOT = str(Path(__file__).parent / "fake_host")


@pytest.fixture(scope="module")
def deployed():
    return find_deployed(ROOT, hostname="hostname")


def by_path(deployed, suffix):
    return next(d for d in deployed if d.path.endswith(suffix))


def test_find_deployed_names_exporters(deployed):
    assert by_path(deployed, "/etc/labgrid/exporter.yaml").exporter == "lablp"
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
    assert config_for_place(_place("lablp", "lablp", "tlab"), deployed) == (shared, ["tlab"])
    assert config_for_place(_place("vpk180", "lablp", "vpk180"), deployed) == (shared, ["vpk180"])
    assert config_for_place(_place("x", "lablp", "*"), deployed) == (shared, ["tlab", "vpk180"])


def test_config_for_place_none_when_other_exporter(deployed):
    assert config_for_place(_place("nemo", "nemo", "tlab"), deployed) is None
    assert config_for_place(_place("lablp", "lablp", "nogroup"), deployed) is None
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
