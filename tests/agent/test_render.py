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
    assert resources["NetworkService"]["address"] == "192.0.2.157"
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
    assert ctx["target_ip"] == "192.0.2.157"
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


# --- Task 9: templates render what the hand configs have -------------------------------

TEMPLATES = sorted(p.stem for p in (CONFIGS / "templates").glob("*.yaml"))
JTAG_TEMPLATES = ["fabric-jtag", "soc-tftp", "zynqmp-jtag"]
# The four templates that had no KuiperRelease before; sdmux/ssh/tftp always export one.
NEW_KUIPER_TEMPLATES = ["fabric-jtag", "rpi-ssh", "soc-selmap", "versal-jtag", "zynqmp-jtag"]
# What every template rendered before the new variables existed (see the test below).
BEFORE = Path(__file__).parent / "rendered_without_new_vars.json"
FABRIC_VARS = {"bitstream_path": "/srv/system_top.bit", "kernel_path": "/srv/simpleImage.strip"}
JTAG_SERIAL = "210308AB1234"
JTAG_CONN = {
    "dut_port": "JTAG",
    "device": "console-exporter",
    "port": "jtag0",
    "port_id": 9,
    "serial_path": JTAG_SERIAL,
}


def _spec_for(spec, template, *, kuiper=True):
    spec["setup"]["template"] = template
    spec["template_vars"] = dict(FABRIC_VARS)
    if not kuiper:
        spec["boot_files"] = {}
    return spec


def _group(spec, hardware=None, redact=True):
    groups = render.render_spec(spec, hardware, CONFIGS, redact=redact)
    assert len(groups) == 1
    return next(iter(groups.values()))


@pytest.mark.parametrize("case", sorted(json.loads(BEFORE.read_text())))
def test_existing_template_output_unchanged_without_new_vars(spec, case):
    """A spec that sets none of the new variables renders exactly what it did before them.

    ``rendered_without_new_vars.json`` was rendered from the templates as they were before
    the JTAG serial, Vivado facts, HA delay, TFTP and Kuiper variables were added, except
    that ``XilinxVivadoTool.xsdb_path`` is now left out instead of rendered as null.
    """
    template, variant = case.split("/")
    _spec_for(spec, template, kuiper=variant == "kuiper")
    want = json.loads(BEFORE.read_text())[case]
    assert render.render_spec(spec, None, CONFIGS) == want


@pytest.mark.parametrize("template", TEMPLATES)
def test_new_variables_add_no_required_field(template):
    """add-hardware asks for these; a new optional variable must not become required."""
    from adi_lg_plugins.tools.netbox import provision

    required = provision.required_template_vars(CONFIGS / "templates" / f"{template}.yaml")
    want = {"target_ip"} | (
        {"bitstream_path", "kernel_path"} if template == "fabric-jtag" else set()
    )
    assert required == want


def test_template_context_jtag_serial(spec):
    assert "jtag_serial" not in render.template_context(spec, None)
    spec["connections"]["jtag"] = dict(JTAG_CONN)
    ctx = render.template_context(spec, None)
    assert ctx["jtag_serial"] == JTAG_SERIAL
    assert ctx["jtag"] is True


@pytest.mark.parametrize("template", [*JTAG_TEMPLATES, "soc-sdmux"])
def test_jtag_serial_rendered_when_set(spec, template):
    _spec_for(spec, template)
    spec["connections"]["jtag"] = dict(JTAG_CONN)
    assert _group(spec)["XilinxDeviceJTAG"]["serial"] == JTAG_SERIAL


@pytest.mark.parametrize("template", JTAG_TEMPLATES)
def test_jtag_serial_absent_when_unset(spec, template):
    _spec_for(spec, template)
    assert "serial" not in _group(spec)["XilinxDeviceJTAG"]


def test_jtag_connection_without_serial_renders_no_serial(spec):
    _spec_for(spec, "zynqmp-jtag")
    spec["connections"]["jtag"] = {**JTAG_CONN, "serial_path": ""}
    assert "serial" not in _group(spec)["XilinxDeviceJTAG"]


@pytest.mark.parametrize("value", ["/dev/ttyUSB3", "cable 1", "x/../y"])
def test_jtag_serial_the_resource_would_refuse_fails_the_render(spec, value):
    """Dropping it would unpin the cable on a host with several: the board fails instead."""
    _spec_for(spec, "zynqmp-jtag")
    spec["connections"]["jtag"] = {**JTAG_CONN, "serial_path": value}
    with pytest.raises(render.RenderError, match="^JTAG serial_path is not a cable serial$"):
        render.render_spec(spec, None, CONFIGS)
    with pytest.raises(render.RenderError):
        render.template_context(spec, None)


@pytest.mark.parametrize("value", [None, ""])
def test_jtag_without_serial_renders_no_serial(spec, value):
    _spec_for(spec, "zynqmp-jtag")
    spec["connections"]["jtag"] = {**JTAG_CONN, "serial_path": value}
    assert "jtag_serial" not in render.template_context(spec, None)
    assert "serial" not in _group(spec)["XilinxDeviceJTAG"]


@pytest.mark.parametrize("delay", ["five", "5s", "nan", "inf", "-1", True, [5]])
def test_bad_homeassistant_delay_fails_the_render(spec, delay):
    spec["connections"]["power"][0]["settings"]["delay"] = delay
    with pytest.raises(render.RenderError) as e:
        render.render_spec(spec, None, CONFIGS)
    assert str(e.value) == "power setting delay is not a number of seconds"


def test_bad_delay_in_template_vars_fails_the_render(spec):
    spec["template_vars"] = {"power_delay": "x"}
    with pytest.raises(render.RenderError, match="delay"):
        render.render_spec(spec, None, CONFIGS)


@pytest.mark.parametrize("port", ["tftp", "69.5", 69.5, "0", 0, "70000", "-1", True])
def test_bad_tftp_port_fails_the_render(spec, port):
    _spec_for(spec, "soc-tftp")
    spec["template_vars"]["tftp_port"] = port
    with pytest.raises(render.RenderError) as e:
        render.render_spec(spec, None, CONFIGS)
    assert str(e.value) == "template var tftp_port is not a port number (1-65535)"


@pytest.mark.parametrize("port", [69, "69", " 3069 ", 65535])
def test_good_tftp_port_renders_as_int(spec, port):
    _spec_for(spec, "soc-tftp")
    spec["template_vars"]["tftp_port"] = port
    assert _group(spec)["TFTPServerResource"]["port"] == int(str(port))


def test_soc_sdmux_exports_jtag_and_vivado_with_a_jtag_connection(spec):
    _spec_for(spec, "soc-sdmux")
    assert not {"XilinxDeviceJTAG", "XilinxVivadoTool"} & set(_group(spec))
    spec["connections"]["jtag"] = {**JTAG_CONN, "serial_path": ""}
    group = _group(spec)
    assert group["XilinxDeviceJTAG"] == {"cls": "XilinxDeviceJTAG", "root_target": 1}
    assert group["XilinxVivadoTool"]["vivado_path"] == "/tools/Xilinx/2025.1/Vivado"


VIVADO = HostHardware(
    vivado=(
        VivadoInstall("/tools/Xilinx/2025.1/Vivado", True),
        VivadoInstall("/tools/Xilinx/2023.2/Vivado", True),
    )
)


def test_vivado_path_from_host_scan_only(spec):
    # The scan fills vivado_path alone: XilinxVivadoTool derives xsdb_path from it, and a
    # hand config that sets only vivado_path must render with no drift.
    ctx = render.template_context(spec, VIVADO)
    assert ctx["vivado_path"] == "/tools/Xilinx/2025.1/Vivado"
    assert "vivado_version" not in ctx and "xsdb_path" not in ctx


def test_vivado_path_from_template_vars_gets_no_scan_facts(spec):
    spec["template_vars"] = {"vivado_path": "/tools/Xilinx/2023.2/Vivado"}
    ctx = render.template_context(spec, VIVADO)
    assert "vivado_version" not in ctx and "xsdb_path" not in ctx


def test_vivado_version_and_xsdb_path_come_from_template_vars(spec):
    spec["template_vars"] = {"vivado_version": "2025.1.1", "xsdb_path": "/opt/xsdb"}
    ctx = render.template_context(spec, VIVADO)
    assert ctx["vivado_version"] == "2025.1.1"
    assert ctx["xsdb_path"] == "/opt/xsdb"


def test_vivado_needs_an_install_with_xsdb(spec):
    hw = HostHardware(vivado=(VivadoInstall("/tools/Xilinx/2025.1/Vivado", False),))
    ctx = render.template_context(spec, hw)
    assert not {"vivado_path", "vivado_version", "xsdb_path"} & set(ctx)


@pytest.mark.parametrize("template", JTAG_TEMPLATES)
def test_scanned_vivado_renders_only_vivado_path(spec, template):
    _spec_for(spec, template)
    tool = _group(spec, VIVADO)["XilinxVivadoTool"]
    assert tool["vivado_path"] == "/tools/Xilinx/2025.1/Vivado"
    # Left out, not null: a published ``xsdb_path: null`` overwrites the path
    # XilinxVivadoTool derives on the client (labgrid copies every parameter).
    assert "version" not in tool and "xsdb_path" not in tool


@pytest.mark.parametrize("template", JTAG_TEMPLATES)
def test_vivado_version_and_xsdb_path_rendered_when_set(spec, template):
    _spec_for(spec, template)
    spec["template_vars"].update(vivado_version="2025.1", xsdb_path="/x/xsdb")
    tool = _group(spec, VIVADO)["XilinxVivadoTool"]
    assert tool["version"] == "2025.1"
    assert tool["xsdb_path"] == "/x/xsdb"


def test_vivado_version_renders_as_a_string(spec):
    _spec_for(spec, "zynqmp-jtag")
    spec["template_vars"]["vivado_version"] = 2023.2
    assert _group(spec)["XilinxVivadoTool"]["version"] == "2023.2"


@pytest.mark.parametrize("delay", [2, "2.5", 7.0])
def test_homeassistant_delay_rendered_when_set(spec, delay):
    spec["connections"]["power"][0]["settings"]["delay"] = delay
    outlet = _group(spec)["HomeAssistantOutlet"]
    assert outlet["delay"] == float(delay)
    assert isinstance(outlet["delay"], float)
    assert outlet["token"] == "<redacted>"


def test_homeassistant_delay_absent_when_unset(spec):
    assert "delay" not in _group(spec)["HomeAssistantOutlet"]
    spec["connections"]["power"][0]["settings"]["delay"] = ""
    assert "delay" not in _group(spec)["HomeAssistantOutlet"]


def test_tftp_server_resource_from_template_vars(spec):
    _spec_for(spec, "soc-tftp")
    assert "TFTPServerResource" not in _group(spec)
    spec["template_vars"].update(tftp_address="10.0.0.156", tftp_port="69", tftp_root="/srv/tftp")
    assert _group(spec)["TFTPServerResource"] == {
        "cls": "TFTPServerResource",
        "address": "10.0.0.156",
        "port": 69,
        "root": "/srv/tftp",
    }


def test_tftp_server_resource_renders_only_the_keys_set(spec):
    _spec_for(spec, "soc-tftp")
    spec["template_vars"]["tftp_root"] = "/var/lib/tftpboot"
    assert _group(spec)["TFTPServerResource"] == {
        "cls": "TFTPServerResource",
        "root": "/var/lib/tftpboot",
    }


@pytest.mark.parametrize("template", TEMPLATES)
def test_kuiper_release_in_every_template_when_set(spec, template):
    _spec_for(spec, template)
    kuiper = _group(spec)["KuiperRelease"]
    bf = spec["boot_files"]
    assert kuiper["release_version"] == bf["kuiper_release"]
    assert kuiper["BOOTBIN_path"] == bf["kuiper_bootbin"]
    assert kuiper["device_tree_path"] == bf["kuiper_devicetree"]
    assert kuiper["kernel_path"] == bf["kuiper_kernel"]


@pytest.mark.parametrize("template", NEW_KUIPER_TEMPLATES)
def test_kuiper_release_absent_when_unset(spec, template):
    _spec_for(spec, template, kuiper=False)
    assert "KuiperRelease" not in _group(spec)


def test_sdmux_paths_from_the_sd_connection_settings(spec):
    spec["connections"]["sd"]["settings"].update(sdmux_path="/dev/sg3", use_with_sdmux=False)
    group = _group(spec)
    assert group["USBSDMuxDevice"]["control_path"] == "/dev/sg3"
    assert group["MassStorageDevice"]["use_with_sdmux"] is False


@pytest.mark.parametrize(("value", "want"), [(True, True), ("false", False), ("True", True)])
def test_use_with_sdmux_setting_is_a_bool(spec, value, want):
    spec["connections"]["sd"]["settings"]["use_with_sdmux"] = value
    assert _group(spec)["MassStorageDevice"]["use_with_sdmux"] is want


@pytest.mark.parametrize("template", TEMPLATES)
def test_every_new_variable_set_gives_valid_resources(spec, template):
    """The client builds ADI resources from these params; a wrong type fails there."""
    from labgrid import Target
    from labgrid.factory import target_factory

    import adi_lg_plugins  # noqa: F401 - registers the ADI resources

    _spec_for(spec, template)
    spec["connections"]["jtag"] = dict(JTAG_CONN)
    spec["connections"]["power"][0]["settings"]["delay"] = "3"
    spec["connections"]["sd"]["settings"]["use_with_sdmux"] = True
    spec["template_vars"].update(tftp_address="10.0.0.156", tftp_port=69, tftp_root="/srv/tftp")
    for name, params in _group(spec, VIVADO, redact=False).items():
        params = dict(params)
        cls = target_factory.resources[params.pop("cls")]
        if cls.__module__.startswith("adi_lg_plugins"):
            cls(Target(f"t9-{template}-{name}"), name=None, **params)
