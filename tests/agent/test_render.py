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
    assert list(groups) == ["ZCU102_AD9081"]
    resources = groups["ZCU102_AD9081"]
    assert {r["cls"] for r in resources.values()} == {
        "KuiperRelease",
        "MassStorageDevice",
        "NetworkService",
        "RawSerialPort",
        "USBSDMuxDevice",
        "HomeAssistantOutlet",
    }
    assert resources["RawSerialPort"]["port"] == spec["connections"]["uart"]["serial_path"]
    assert resources["NetworkService"]["address"] == "10.0.0.157"
    kuiper = resources["KuiperRelease"]
    bf = spec["boot_files"]
    assert kuiper["release_version"] == bf["kuiper_release"]
    assert kuiper["BOOTBIN_path"] == bf["kuiper_bootbin"]
    assert kuiper["device_tree_path"] == bf["kuiper_devicetree"]
    assert kuiper["kernel_path"] == bf["kuiper_kernel"]
    assert resources["HomeAssistantOutlet"]["entity_id"] == "switch.lab_outlet_4"
    assert resources["HomeAssistantOutlet"]["token"] == "<redacted>"
    assert resources["HomeAssistantOutlet"]["url"] == '{{ env["HOMEASSISTANT_URL"] }}'


def test_no_setup_raises_render_error(spec):
    spec["setup"] = None
    with pytest.raises(render.RenderError, match="no setup"):
        render.render_spec(spec, None, CONFIGS)


def test_missing_template_raises_render_error(spec):
    spec["setup"]["template"] = "nope"
    with pytest.raises(render.RenderError, match="nope"):
        render.render_spec(spec, None, CONFIGS)


def test_missing_variable_names_it_without_rendered_text(spec):
    spec["connections"]["power"] = []  # vesync fragment needs power_* fields
    with pytest.raises(render.RenderError, match="power_") as e:
        render.render_spec(spec, None, CONFIGS)
    assert "HomeAssistantOutlet" not in str(e.value)


def test_template_context(spec):
    ctx = render.template_context(spec, None)
    assert ctx["chip"] == "ad9081"
    assert ctx["carrier"] == "zcu102"
    assert ctx["target_ip"] == "10.0.0.157"
    assert ctx["serial_port"] == spec["connections"]["uart"]["serial_path"]
    assert ctx["sdmux_path"] == "/dev/sg0"
    assert ctx["boot_partition"].endswith("-part1")
    assert ctx["power"] == "homeassistant"
    assert ctx["power_outlet"] == "switch.lab_outlet_4"
    assert ctx["kuiper_kernel"] == "release:zynqmp-common/Image"
    assert "vivado_path" not in ctx


def test_setup_defaults_under_template_vars(spec):
    spec["setup"]["defaults"] = {"timeout": 30, "chip": "x"}
    spec["template_vars"] = {"timeout": 60}
    ctx = render.template_context(spec, None)
    assert ctx["timeout"] == 60
    assert ctx["chip"] == "ad9081"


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
    assert "kuiper_kernel" not in ctx


def test_template_cannot_execute_code(spec, tmp_path):
    tdir = tmp_path / "templates"
    tdir.mkdir()
    (tdir / "evil.yaml").write_text("g:\n  x: {{ ''.__class__.__mro__ }}\n")
    spec["setup"]["template"] = "evil"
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


@pytest.mark.parametrize(
    ("settings", "outlet", "cls", "param", "value"),
    [
        # A plug netbox-dut's add-board wizard creates: device fields in labgrid_power, the
        # outlet answer only in the name of the plug's single NetBox outlet.
        ({"type": "apc", "address": "pdu1"}, "5", "APCOutlet", "outlet", 5),
        ({"type": "sispm", "match": "pci-0000:00:14.0-usb-0:2"}, "0", "SiSPMPowerPort", "index", 0),
        # blank outlet answer: the outlet is named "1" and read back as the whole plug
        ({"type": "kasa", "host": "plug1"}, "1", "KasaOutlet", "outlets", None),
    ],
)
def test_wizard_made_plug_renders_its_outlet_from_the_outlet_name(
    spec, settings, outlet, cls, param, value
):
    spec["connections"]["power"] = [
        {
            "dut_port": "PWR",
            "device": "p",
            "device_id": 1,
            "outlet": outlet,
            "outlets": 1,
            "settings": settings,
        }
    ]
    resource = render.render_spec(spec, None, CONFIGS)["ZCU102_AD9081"][cls]
    assert resource[param] == value
