import json
import os
from pathlib import Path

import pytest

from adi_lg_plugins.agent import render
from adi_lg_plugins.tools.netbox.discover import HostHardware, VivadoInstall

GOLDEN = Path(__file__).parent / "board_spec_v1.json"
CONFIGS = Path(__file__).resolve().parents[2] / "exporter_configs"


@pytest.fixture
def spec():
    return json.loads(GOLDEN.read_text())


def test_golden_spec_renders_soc_sdmux(spec):
    groups = render.render_spec(spec, None, CONFIGS)
    assert list(groups) == ["ZCU102_ADRV9009"]
    resources = groups["ZCU102_ADRV9009"]
    assert {r["cls"] for r in resources.values()} == {
        "KuiperRelease",
        "MassStorageDevice",
        "NetworkService",
        "RawSerialPort",
        "USBSDMuxDevice",
        "HomeAssistantOutlet",
    }
    assert resources["RawSerialPort"]["port"] == spec["connections"]["uart"]["serial_path"]
    assert resources["NetworkService"]["address"] == "10.0.0.50"
    assert resources["HomeAssistantOutlet"]["entity_id"] == "switch.zcu102"
    assert resources["HomeAssistantOutlet"]["token"] == "<redacted>"
    assert resources["HomeAssistantOutlet"]["url"] == '{{ env["HOMEASSISTANT_URL"] }}'


def test_no_setup_raises_render_error(spec):
    spec["setup"] = None
    with pytest.raises(render.RenderError, match="no setup"):
        render.render_spec(spec, None, CONFIGS)


def test_missing_template_raises_render_error(spec):
    spec["setup"]["template"] = "nope.yaml.j2"
    with pytest.raises(render.RenderError, match="nope"):
        render.render_spec(spec, None, CONFIGS)


def test_missing_variable_names_it_without_rendered_text(spec):
    spec["connections"]["power"] = []  # vesync fragment needs power_* fields
    with pytest.raises(render.RenderError, match="power_") as e:
        render.render_spec(spec, None, CONFIGS)
    assert "HomeAssistantOutlet" not in str(e.value)


def test_template_context(spec):
    ctx = render.template_context(spec, None)
    assert ctx["chip"] == "adrv9009"
    assert ctx["carrier"] == "zcu102"
    assert ctx["target_ip"] == "10.0.0.50"
    assert ctx["serial_port"] == "/dev/serial/by-id/usb-FTDI-if00"
    assert ctx["sdmux_path"] == "/dev/usb-sd-mux/id-0"
    assert ctx["boot_partition"] == "1"
    assert ctx["power"] == "homeassistant"
    assert ctx["power_outlet"] == "switch.zcu102"
    assert ctx["timeout"] == 30
    assert ctx["kernel"].endswith(".dtb")
    assert "vivado_path" not in ctx


def test_sparse_spec_context_leaves_unset_keys_out():
    ctx = render.template_context({"spec_version": 1, "connections": {}}, None)
    assert ctx == {}


def test_vivado_path_from_template_vars_else_host(spec):
    hw = HostHardware(vivado=(VivadoInstall("/opt/Xilinx/Vivado/2023.2", True),))
    assert render.template_context(spec, hw)["vivado_path"] == "/opt/Xilinx/Vivado/2023.2"
    spec["template_vars"]["vivado_path"] = "/custom"
    assert render.template_context(spec, hw)["vivado_path"] == "/custom"


def test_kuiper_boot_files(spec):
    spec["boot_files"] = {"kuiper_release": "2023_R2_P1", "kuiper_bootbin": "r/BOOT.BIN"}
    ctx = render.template_context(spec, None)
    assert ctx["kuiper_release"] == "2023_R2_P1"
    assert ctx["kuiper_bootbin"] == "r/BOOT.BIN"


def test_template_cannot_execute_code(spec, tmp_path):
    tdir = tmp_path / "templates"
    tdir.mkdir()
    (tdir / "evil.yaml").write_text("g:\n  x: {{ ''.__class__.__mro__ }}\n")
    spec["setup"]["template"] = "evil.yaml"
    with pytest.raises(render.RenderError):
        render.render_spec(spec, None, tmp_path)


def test_expected_tags_adds_power_driver(spec):
    tags = render.expected_tags(spec)
    assert tags["power-driver"] == "HomeAssistantPowerDriver"
    assert "power-output-driver" not in tags
    assert tags["carrier"] == "zcu102"


def test_expected_tags_without_power_settings(spec):
    spec["connections"]["power"] = []
    assert render.expected_tags(spec) == spec["tags"]


@pytest.mark.skipif(not os.environ.get("NETBOX_DUT_REPO"), reason="NETBOX_DUT_REPO not set")
def test_golden_file_identical_to_netbox_dut():
    theirs = Path(os.environ["NETBOX_DUT_REPO"]) / "tests/contract/board_spec_v1.json"
    assert GOLDEN.read_bytes() == theirs.read_bytes()
