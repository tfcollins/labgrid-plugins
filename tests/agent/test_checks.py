import copy
import json
from pathlib import Path

import pytest

from adi_lg_plugins.agent import checks
from adi_lg_plugins.agent.deployed import DeployedConfig
from adi_lg_plugins.agent.render import expected_tags, render_spec
from adi_lg_plugins.tools.netbox.discover import (
    HostHardware,
    JTAGCable,
    SDMux,
    SerialAdapter,
    VivadoInstall,
)

GOLDEN = Path(__file__).parent / "board_spec_v1.json"
CONFIGS = Path(__file__).resolve().parents[2] / "exporter_configs"


@pytest.fixture
def spec():
    return json.loads(GOLDEN.read_text())


@pytest.fixture
def rendered(spec):
    return render_spec(spec, None, CONFIGS)


@pytest.fixture
def place(spec):
    return {
        "name": "mini2",
        "tags": expected_tags(spec),
        "matches": [{"exporter": "mini2", "group": "tlab", "cls": "*"}],
    }


CATALOG = {"boards": {"AD9081": {"carriers": {"zcu102": {}}, "aliases": ["ad9082"]}}}


def _status(outcome, kind, item=None):
    return [i.status for i in outcome.items if i.kind == kind and item in (None, i.item)]


def test_check_records_pass_on_matching_config(spec, rendered, place):
    deployed = DeployedConfig(
        "/etc/labgrid/mini2.yaml", "mini2", {"tlab": copy.deepcopy(rendered["ZCU102_AD9081"])}
    )
    out = checks.check_records(spec, rendered, deployed, ["tlab"], place, CATALOG)
    assert out.level == 1
    assert out.status == "pass", [i for i in out.items if i.status != "pass"]
    assert {i.kind for i in out.items} == {"netbox", "config", "tags", "place", "catalog"}


def test_extra_place_tags_are_one_drift_item(spec, rendered, place):
    # M8: tags on the place that NetBox's spec doesn't hold; keys only, sorted
    place["tags"]["zeta"] = "hunter2"
    place["tags"]["alpha"] = "1"
    deployed = DeployedConfig("p", "mini2", {"g": copy.deepcopy(rendered["ZCU102_AD9081"])})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    (extra,) = [i for i in out.items if i.kind == "tags" and i.item == "extra"]
    assert extra.status == "drift" and out.status == "drift"
    assert extra.message == "place has tags the spec does not: alpha, zeta"
    assert "hunter2" not in extra.message
    out = checks.check_records(spec, rendered, deployed, ["g"], None, CATALOG)
    assert not [i for i in out.items if i.item == "extra"]


def test_check_records_sparse_spec(spec):
    spec["setup"] = None
    spec["missing"] = ["setup", "uart.serial_path"]
    spec["connections"]["uart"]["serial_path"] = None
    out = checks.check_records(spec, None, None, [], None, None)
    assert out.status == "drift"
    assert _status(out, "netbox") == ["drift", "drift"]
    assert _status(out, "config") == ["unknown"]
    assert _status(out, "catalog") == ["unknown"]


def test_tag_drift_lists_keys(spec, rendered, place):
    place["tags"]["carrier"] = "zc706"
    del place["tags"]["runner"]
    deployed = DeployedConfig("p", "mini2", {"g": rendered["ZCU102_AD9081"]})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    assert out.status == "drift"
    assert _status(out, "tags", "carrier") == ["drift"]
    assert _status(out, "tags", "runner") == ["drift"]
    assert _status(out, "tags", "hdl-config") == ["pass"]
    msg = next(i.message for i in out.items if i.item == "carrier")
    assert "zc706" in msg and "zcu102" in msg


def test_group_name_difference_is_not_drift(spec, rendered, place):
    deployed = DeployedConfig("p", "mini2", {"tlab": copy.deepcopy(rendered["ZCU102_AD9081"])})
    out = checks.check_records(spec, rendered, deployed, ["tlab"], place, CATALOG)
    assert _status(out, "config") == ["pass"]


def test_config_drift_names_class_and_keys_not_values(spec, rendered, place):
    dep = copy.deepcopy(rendered["ZCU102_AD9081"])
    dep["RawSerialPort"]["port"] = "/dev/ttyUSB9"
    dep["NetworkService"]["password"] = "<redacted>"
    rendered["ZCU102_AD9081"]["NetworkService"]["password"] = "<redacted>"
    del dep["USBSDMuxDevice"]
    deployed = DeployedConfig("p", "mini2", {"g": dep})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    assert _status(out, "config", "RawSerialPort") == ["drift"]
    assert _status(out, "config", "USBSDMuxDevice") == ["drift"]
    assert _status(out, "config", "NetworkService") == []
    msg = next(i.message for i in out.items if i.item == "RawSerialPort")
    assert "port" in msg and "ttyUSB9" not in msg


def test_unset_rendered_key_matches_a_hand_config_without_it(spec, rendered, place):
    # Templates render an unset optional as null; a hand config just omits the key.
    rendered["ZCU102_AD9081"]["RawSerialPort"]["extra"] = None
    dep = copy.deepcopy(rendered["ZCU102_AD9081"])
    del dep["RawSerialPort"]["extra"]
    deployed = DeployedConfig("p", "mini2", {"g": dep})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    assert _status(out, "config") == ["pass"]


@pytest.mark.parametrize(
    ("hand", "want"), [("/x", None), (None, "/x")], ids=["hand-set", "render-set"]
)
def test_one_sided_optional_key_is_drift(spec, rendered, place, hand, want):
    rendered["ZCU102_AD9081"]["RawSerialPort"]["xsdb_path"] = want
    dep = copy.deepcopy(rendered["ZCU102_AD9081"])
    dep["RawSerialPort"]["xsdb_path"] = hand
    deployed = DeployedConfig("p", "mini2", {"g": dep})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    (item,) = _items(out, "config", "RawSerialPort")
    assert item.status == "drift" and "xsdb_path" in item.message


@pytest.mark.parametrize(
    ("cls", "key", "value"),
    [("HomeAssistantOutlet", "delay", 5.0), ("RawSerialPort", "speed", 115200)],
    ids=["ha-delay", "serial-speed"],
)
@pytest.mark.parametrize("side", ["hand", "render"])
def test_value_equal_to_resource_default_matches_an_absent_key(
    spec, rendered, place, cls, key, value, side
):
    # tron and lablp hand files spell out HomeAssistantOutlet delay: 5.0, labgrid's default,
    # while the render omits it; both mean the same, so that is not drift.
    group = rendered["ZCU102_AD9081"]
    group[cls].pop(key, None)
    dep = copy.deepcopy(group)
    (dep if side == "hand" else group)[cls][key] = value
    deployed = DeployedConfig("p", "mini2", {"g": dep})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    assert _status(out, "config") == ["pass"]


def test_value_other_than_resource_default_is_still_drift(spec, rendered, place):
    rendered["ZCU102_AD9081"]["HomeAssistantOutlet"].pop("delay", None)
    dep = copy.deepcopy(rendered["ZCU102_AD9081"])
    dep["HomeAssistantOutlet"]["delay"] = 8.0
    deployed = DeployedConfig("p", "mini2", {"g": dep})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    (item,) = _items(out, "config", "HomeAssistantOutlet")
    assert item.status == "drift" and "delay" in item.message


def test_unknown_resource_class_compares_as_written(spec, rendered, place):
    rendered["ZCU102_AD9081"]["NoSuchResource"] = {"cls": "NoSuchResource"}
    dep = copy.deepcopy(rendered["ZCU102_AD9081"])
    dep["NoSuchResource"]["delay"] = 5.0
    deployed = DeployedConfig("p", "mini2", {"g": dep})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    assert _status(out, "config", "NoSuchResource") == ["drift"]


def test_nuc_hand_config_has_no_config_drift(spec, place):
    # nuc: VCU118 + DAQ3, fabric-jtag; hand config sets only vivado_path and the cable serial.
    serial, vivado = "210308A3BB8D", "/tools/Xilinx/2025.1/Vivado"
    spec["setup"]["template"] = "fabric-jtag"
    spec["template_vars"] = {
        "kernel_path": "/srv/simpleImage.strip",
        "bitstream_path": "/srv/system_top.bit",
        "root_target": 1,
        "microblaze_target": 2,
    }
    spec["connections"]["jtag"] = {"dut_port": "JTAG", "device": "d", "serial_path": serial}
    hw = HostHardware(vivado=(VivadoInstall(vivado, True),))
    rendered = render_spec(spec, hw, CONFIGS)
    (group,) = rendered
    hand = {
        name: {k: v for k, v in params.items() if v is not None}
        for name, params in rendered[group].items()
    }
    assert hand["XilinxVivadoTool"] == {"cls": "XilinxVivadoTool", "vivado_path": vivado}
    assert hand["XilinxDeviceJTAG"]["serial"] == serial
    deployed = DeployedConfig("p", "mini2", {group: hand})
    out = checks.check_records(spec, rendered, deployed, [group], place, CATALOG)
    config = _items(out, "config")
    assert config and {i.status for i in config} == {"pass"}, config


def test_redacted_keys_are_ignored(spec, rendered, place):
    dep = copy.deepcopy(rendered["ZCU102_AD9081"])
    dep["NetworkService"]["password"] = "other"  # one side redacted: not comparable
    deployed = DeployedConfig("p", "mini2", {"g": dep})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    assert _status(out, "config") == ["pass"]


def test_deployed_error_is_unknown(spec, rendered, place):
    deployed = DeployedConfig("p", "mini2", {}, error="ScannerError at line 3")
    out = checks.check_records(spec, rendered, deployed, [], place, CATALOG)
    assert _status(out, "config") == ["unknown"]


def test_place_missing_and_catalog(spec, rendered):
    deployed = DeployedConfig("p", "mini2", {"g": rendered["ZCU102_AD9081"]})
    out = checks.check_records(spec, rendered, deployed, ["g"], None, {"boards": {}})
    assert _status(out, "place") == ["drift"]
    assert _status(out, "catalog") == ["drift"]
    out = checks.check_records(
        spec, rendered, deployed, ["g"], {"tags": {}, "matches": []}, CATALOG
    )
    assert _status(out, "place") == ["drift"]


def test_catalog_alias_and_coordinator_down(spec, rendered, place):
    spec["chip"] = "AD9082"
    deployed = DeployedConfig("p", "mini2", {"g": rendered["ZCU102_AD9081"]})
    out = checks.check_records(spec, rendered, deployed, ["g"], place, CATALOG)
    assert _status(out, "catalog") == ["pass"]
    out = checks.check_records(spec, rendered, deployed, ["g"], None, None, places_known=False)
    assert _status(out, "place") == ["unknown"]
    assert set(_status(out, "tags")) == {"unknown"}


def _hw(spec, serial=True, sd=True, jtag=True):
    link = spec["connections"]["uart"]["serial_path"]
    return HostHardware(
        serial=(
            SerialAdapter(link if serial else "/dev/serial/by-id/other", "/dev/ttyUSB0", "x", "1"),
        ),
        jtag=(JTAGCable("Digilent", "0403:6014", "2"),) if jtag else (),
        sdmuxes=(SDMux("000000001234", "/dev/sg0", "/dev/disk/by-id/x"),) if sd else (),
    )


RES = [
    {
        "exporter": "mini2",
        "group": "g",
        "cls": "RawSerialPort",
        "name": "RawSerialPort",
        "avail": True,
    },
    {"exporter": "mini2", "group": "other", "cls": "X", "name": "X", "avail": False},
]


def test_check_hardware_pass(spec):
    out = checks.check_hardware(spec, _hw(spec), RES, "mini2", ["g"])
    assert out.level == 2
    assert _status(out, "uart", "Console") == ["pass"]
    assert _status(out, "sd", "SD") == ["pass"]
    assert _status(out, "coordinator") == ["pass"]
    assert out.status == "unknown"  # power


def test_check_hardware_missing_serial_is_fail(spec):
    out = checks.check_hardware(spec, _hw(spec, serial=False, sd=False), RES, "mini2", ["g"])
    assert _status(out, "uart", "Console") == ["fail"]
    assert _status(out, "sd", "SD") == ["fail"]
    assert out.status == "drift"


def test_check_hardware_jtag(spec):
    spec["connections"]["jtag"] = {"dut_port": "JTAG", "device": "d"}
    assert _status(checks.check_hardware(spec, _hw(spec), RES, "mini2", ["g"]), "jtag", "JTAG") == [
        "pass"
    ]


def test_check_hardware_jtag_absent_is_unknown(spec):
    # On-board probes (ZC706, ZCU102, VCU118) only enumerate while the board is powered, and
    # labgrid leaves boards off between jobs: an absent cable is not evidence of a fault.
    spec["connections"]["jtag"] = {"dut_port": "JTAG", "device": "d"}
    out = checks.check_hardware(spec, _hw(spec, jtag=False), RES, "mini2", ["g"])
    assert _status(out, "jtag", "JTAG") == ["unknown"]
    assert out.status != "drift"


def test_check_hardware_jtag_cable_serial_on_host_passes(spec):
    # JTAG serial_path is a bare cable serial (as render requires), never a /dev link.
    spec["connections"]["jtag"] = {"dut_port": "JTAG", "device": "d", "serial_path": "2"}
    out = checks.check_hardware(spec, _hw(spec), RES, "mini2", ["g"])
    assert _status(out, "jtag", "JTAG") == ["pass"]
    assert "JTAG cable 2 is on the host" in str(out)


def test_check_hardware_jtag_cable_serial_absent_is_unknown(spec):
    spec["connections"]["jtag"] = {
        "dut_port": "JTAG",
        "device": "d",
        "serial_path": "210308A3BB8D",
    }
    out = checks.check_hardware(spec, _hw(spec), RES, "mini2", ["g"])
    assert _status(out, "jtag", "JTAG") == ["unknown"]
    out = checks.check_hardware(spec, _hw(spec, jtag=False), RES, "mini2", ["g"])
    assert _status(out, "jtag", "JTAG") == ["unknown"]
    assert out.status != "drift"


def test_check_hardware_jtag_dev_path_on_host_passes(spec):
    link = spec["connections"]["uart"]["serial_path"]
    assert "/" in link
    spec["connections"]["jtag"] = {"dut_port": "JTAG", "device": "d", "serial_path": link}
    out = checks.check_hardware(spec, _hw(spec), RES, "mini2", ["g"])
    assert _status(out, "jtag", "JTAG") == ["pass"]


def test_check_hardware_jtag_missing_serial_path_still_fails(spec):
    spec["connections"]["jtag"] = {"dut_port": "JTAG", "device": "d", "serial_path": "/dev/nope"}
    out = checks.check_hardware(spec, _hw(spec, jtag=False), RES, "mini2", ["g"])
    assert _status(out, "jtag", "JTAG") == ["fail"]


def test_check_hardware_coordinator_down_is_unknown(spec):
    out = checks.check_hardware(spec, _hw(spec), None, "mini2", ["g"])
    assert _status(out, "coordinator") == ["unknown"]
    res = [dict(RES[0], avail=False)]
    out = checks.check_hardware(spec, _hw(spec), res, "mini2", ["g"])
    assert _status(out, "coordinator") == ["fail"]
    out = checks.check_hardware(spec, _hw(spec), [], "mini2", ["g"])
    assert _status(out, "coordinator") == ["fail"]


def test_power_unknown_in_phase1(spec):
    out = checks.check_hardware(spec, _hw(spec), RES, "mini2", ["g"])
    (power,) = [i for i in out.items if i.kind == "power"]
    assert (power.item, power.status, power.message) == (
        "Power 1",
        "unknown",
        "not checked in phase 1",
    )
    spec["connections"]["power"] = []
    out = checks.check_hardware(spec, _hw(spec), RES, "mini2", ["g"])
    assert [i.item for i in out.items if i.kind == "power"] == ["power"]


def test_sparse_hardware(spec):
    spec["connections"] = {"power": [], "uart": None, "jtag": None, "sd": None, "ethernet": []}
    out = checks.check_hardware(spec, HostHardware(), None, None, [])
    assert out.status == "unknown"


def test_outcome_payload(spec):
    out = checks.Outcome(1, "pass", [checks.Item("netbox", "missing", "pass", "ok")])
    assert checks.outcome_payload("mini2", out) == {
        "board": "mini2",
        "level": 1,
        "status": "pass",
        "items": [{"kind": "netbox", "item": "missing", "status": "pass", "message": "ok"}],
    }


# --- Task 8: resource names and place matches -------------------------------------------


def _deployed(rendered, group="tlab", exporter="mini2"):
    return DeployedConfig(
        "/etc/labgrid/mini2.yaml", exporter, {group: copy.deepcopy(rendered["ZCU102_AD9081"])}
    )


def _items(out, kind, item=None):
    return [i for i in out.items if i.kind == kind and item in (None, i.item)]


def test_resource_name_difference_is_drift(spec, rendered, place):
    deployed = _deployed(rendered)
    cls_name = next(iter(deployed.groups["tlab"]))
    deployed.groups["tlab"]["Renamed" + cls_name] = {
        "cls": cls_name,
        **dict(deployed.groups["tlab"].pop(cls_name) or {}),
    }
    out = checks.check_records(spec, rendered, deployed, ["tlab"], place, CATALOG, exporter="mini2")
    (names,) = _items(out, "config", "names")
    assert names.status == "drift"
    assert names.message.startswith("resource names differ: rendered ")
    assert "deployed " in names.message


def test_group_name_difference_with_matching_place_is_not_drift(spec, rendered, place):
    deployed = _deployed(rendered, group="othergroup")
    place["matches"][0]["group"] = "othergroup"
    out = checks.check_records(
        spec, rendered, deployed, ["othergroup"], place, CATALOG, exporter="mini2"
    )
    assert out.status == "pass", [i for i in out.items if i.status != "pass"]


def test_place_with_two_matches_is_drift(spec, rendered, place):
    place["matches"].append({"exporter": "mini2", "group": "tlab", "cls": "Other"})
    out = checks.check_records(
        spec, rendered, _deployed(rendered), ["tlab"], place, CATALOG, exporter="mini2"
    )
    assert _status(out, "place") == ["drift"]


def test_place_match_with_rename_is_drift(spec, rendered, place):
    place["matches"][0]["rename"] = "x"
    out = checks.check_records(
        spec, rendered, _deployed(rendered), ["tlab"], place, CATALOG, exporter="mini2"
    )
    assert _status(out, "place") == ["drift"]


def test_place_match_other_exporter_is_drift(spec, rendered, place):
    out = checks.check_records(
        spec, rendered, _deployed(rendered), ["tlab"], place, CATALOG, exporter="dut-mini2"
    )
    (item,) = _items(out, "place")
    assert item.status == "drift" and "dut-mini2" in item.message


def test_place_match_group_not_deployed_is_drift(spec, rendered, place):
    place["matches"][0]["group"] = "nope"
    out = checks.check_records(
        spec, rendered, _deployed(rendered), ["tlab"], place, CATALOG, exporter="mini2"
    )
    assert _status(out, "place") == ["drift"]


def test_place_without_expected_exporter_skips_only_exporter_equality(spec, rendered, place):
    place["matches"][0]["exporter"] = "whatever"
    out = checks.check_records(spec, rendered, _deployed(rendered), ["tlab"], place, CATALOG)
    assert _status(out, "place") == ["pass"]
    place["matches"][0]["rename"] = "x"
    out = checks.check_records(spec, rendered, _deployed(rendered), ["tlab"], place, CATALOG)
    assert _status(out, "place") == ["drift"]
