import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

from adi_lg_plugins.agent.deployed import DeployedConfig
from adi_lg_plugins.agent.propose import COMPUTED_TAGS, Proposal, guess_setup, proposals_for
from adi_lg_plugins.tools.netbox.discover import HostHardware, VivadoInstall

GOLDEN = Path(__file__).parent / "board_spec_v1.json"
CONFIGS = Path(__file__).resolve().parents[2] / "exporter_configs"
SETUPS = [
    {"slug": "soc-ssh", "template": "soc-ssh", "boot_strategy": "BootFPGASoCSSH"},
    {"slug": "soc-sdmux", "template": "soc-sdmux", "boot_strategy": "BootFPGASoC"},
    {"slug": "soc-tftp", "template": "soc-tftp", "boot_strategy": "BootFPGASoCTFTP"},
]
TAGS = {
    "boot-strategy": "BootFPGASoC",
    "carrier": "zcu102",
    "daughter-board": "ad9081",
    "hdl-config": "m8_l4_vcxo122p88",
    "runner": "hw-bq",
}


def sdmux_config(password="analog"):
    return DeployedConfig(
        "/etc/labgrid/mini2.yaml",
        "mini2",
        {
            "ZCU102_AD9081": {
                "NetworkService": {
                    "cls": "NetworkService",
                    "address": "192.0.2.157",
                    "username": "root",
                    "password": password,
                },
                "RawSerialPort": {"cls": "RawSerialPort", "port": "/dev/ttyUSB0"},
                "USBSDMuxDevice": {"cls": "USBSDMuxDevice", "control_path": "/dev/sg0"},
                "MassStorageDevice": {"cls": "MassStorageDevice", "path": "/dev/x"},
                "KuiperRelease": {
                    "cls": "KuiperRelease",
                    "release_version": "2023_R2_P1",
                    "BOOTBIN_path": "release:a/BOOT.BIN",
                    "device_tree_path": None,
                    "kernel_path": None,
                },
                "VesyncOutlet": {"cls": "VesyncOutlet", "outlet_names": "x"},
            }
        },
    )


@pytest.fixture
def full():
    return json.loads(GOLDEN.read_text())


@pytest.fixture
def sparse(full):
    spec = copy.deepcopy(full)
    spec.update(
        setup=None,
        carrier=None,
        chip=None,
        target_ip=None,
        board_record=None,
        missing=["board", "setup"],
        tags={"board-location": "homelab"},
    )
    spec["connections"].update(sd=None, jtag=None)
    spec["connections"]["uart"]["serial_path"] = None
    return spec


def run(spec, deployed=None, tags=TAGS, groups=("ZCU102_AD9081",)):
    place = {"name": "mini2", "tags": dict(tags)}
    return proposals_for(
        "mini2", spec, deployed, list(groups), place, SETUPS, "mini2-host", CONFIGS
    )


def by_kind(props, kind):
    return [p for p in props if p.kind == kind]


def test_computed_tags_twin():
    assert COMPUTED_TAGS == (
        "boot-strategy",
        "carrier",
        "daughter-board",
        "runner",
        "board-location",
    )


def test_missing_device_not_applicable():
    [p] = proposals_for("ghost", None, None, [], None, SETUPS, "h", CONFIGS)
    assert (p.kind, p.applicable, p.ops) == ("missing-device", False, [])
    assert p.summary == "No NetBox device named ghost; onboard it with adi-lg netbox add-hardware"


SEED = [  # slug -> boot_strategy, as in netbox-dut's 0002_seed.py
    ("fabric-jtag", "BootFabric"),
    ("rpi-ssh", "BootRPI"),
    ("soc-sdmux", "BootFPGASoC"),
    ("soc-selmap", "BootSelMap"),
    ("soc-ssh", "BootFPGASoCSSH"),
    ("soc-tftp", "BootFPGASoCTFTP"),
    ("zynqmp-jtag", "BootZynqMPJTAG"),
]
ALL_SETUPS = [{"slug": s, "template": s, "boot_strategy": b} for s, b in SEED]
_JTAG = ["NetworkService", "RawSerialPort", "XilinxDeviceJTAG", "XilinxVivadoTool"]
_KUIPER = ["KuiperRelease", "NetworkService", "RawSerialPort"]
# The classes each real prod host's exporter config deploys (`location` is never a class).
REAL_HOSTS = {
    "mini2": (
        "BootFPGASoC",
        ["KuiperRelease", "MassStorageDevice", "NetworkService", "RawSerialPort"]
        + ["USBSDMuxDevice", "VesyncOutlet", "XilinxDeviceJTAG", "XilinxVivadoTool"],
        "soc-sdmux",
    ),
    "bq": (
        "BootFPGASoCTFTP",
        ["HomeAssistantOutlet", "TFTPServerResource"] + _KUIPER + _JTAG[2:],
        "soc-tftp",
    ),
    "nemo": (
        "BootFPGASoCTFTP",
        ["HomeAssistantOutlet", "TFTPServerResource"] + _KUIPER + _JTAG[2:],
        "soc-tftp",
    ),
    "nuc": ("BootFabric", ["VesyncOutlet"] + _JTAG, "fabric-jtag"),
    "tron": ("BootZynqMPJTAG", ["HomeAssistantOutlet", "KuiperRelease"] + _JTAG, "zynqmp-jtag"),
}


@pytest.mark.parametrize("host", REAL_HOSTS)
def test_guess_setup_real_hosts(host):
    strategy, classes, want = REAL_HOSTS[host]
    assert guess_setup(set(classes), strategy, ALL_SETUPS, CONFIGS) == want


def test_guess_setup_needs_matching_strategy():
    # mini2's classes satisfy several templates, but only the tagged strategy's setups count
    _, classes, _ = REAL_HOSTS["mini2"]
    assert guess_setup(set(classes), "BootFPGASoCSSH", ALL_SETUPS, CONFIGS) == "soc-ssh"
    assert guess_setup(set(classes), "BootNope", ALL_SETUPS, CONFIGS) is None
    assert guess_setup(set(classes), None, ALL_SETUPS, CONFIGS) is None


def test_guess_setup_most_resources_then_slug():
    classes = set(REAL_HOSTS["mini2"][1])
    two = [
        {"slug": "soc-ssh", "template": "soc-ssh", "boot_strategy": "X"},
        {"slug": "soc-sdmux", "template": "soc-sdmux", "boot_strategy": "X"},
    ]
    assert guess_setup(classes, "X", two, CONFIGS) == "soc-sdmux"  # 4 resources beat 3
    tie = [
        {"slug": "soc-tftp", "template": "soc-tftp", "boot_strategy": "X"},
        {"slug": "fabric-jtag", "template": "fabric-jtag", "boot_strategy": "X"},
    ]
    assert guess_setup(classes | {"TFTPServerResource"}, "X", tie, CONFIGS) == "soc-tftp"  # 5 vs 4
    tie = [
        {"slug": "b", "template": "rpi-ssh", "boot_strategy": "X"},
        {"slug": "a", "template": "soc-selmap", "boot_strategy": "X"},
    ]
    assert guess_setup(classes, "X", tie, CONFIGS) == "a"  # same resources: lowest slug


def test_guess_setup_none_when_template_not_covered():
    # a template resource (the SD mux) is missing from the deployed classes
    assert guess_setup({"NetworkService", "RawSerialPort"}, "BootFPGASoC", SETUPS, CONFIGS) is None
    assert guess_setup({"XilinxDeviceJTAG"}, "BootFPGASoC", SETUPS, CONFIGS) is None
    assert guess_setup(set(), "BootFPGASoC", SETUPS, CONFIGS) is None


def test_adopt_mini2_like(sparse):
    props = run(sparse, sdmux_config())
    [adopt] = by_kind(props, "adopt")
    [op] = adopt.ops
    assert op["op"] == "set_board" and op["board"] == "mini2"
    f = op["fields"]
    assert f["setup"] == "soc-sdmux" and f["state"] == "active"
    assert f["exporter_host"] == "mini2-host"
    assert f["extra_tags"] == {"hdl-config": "m8_l4_vcxo122p88"}
    assert f["kuiper_release"] == "2023_R2_P1" and f["kuiper_bootbin"] == "release:a/BOOT.BIN"
    assert set(op["before"]) == set(f) and all(v is None for v in op["before"].values())
    fields = {p.ops[0]["field"]: p.ops[0] for p in by_kind(props, "set-field")}
    assert set(fields) == {"carrier", "daughter_board", "runner_label"}
    assert fields["carrier"]["after"] == "zcu102" and fields["carrier"]["id"] == 42
    assert fields["runner_label"]["before"] is None
    assert fields["daughter_board"]["model"] == "dcim.device"


def test_unmatched_setup_is_unmanaged(sparse):
    props = run(sparse, sdmux_config(), tags={**TAGS, "boot-strategy": "BootVPK180"})
    [adopt] = by_kind(props, "adopt")
    f = adopt.ops[0]["fields"]
    assert f["state"] == "unmanaged" and "setup" not in f


def test_adopt_skipped_when_board_complete(full):
    assert by_kind(run(full, sdmux_config()), "adopt") == []


def test_adopt_when_board_exists_without_setup(full):
    full["missing"] = ["setup"]
    full["board_record"].update(setup=None, state="active")
    [adopt] = by_kind(run(full, sdmux_config()), "adopt")
    op = adopt.ops[0]
    assert op["fields"]["setup"] == "soc-sdmux" and "state" not in op["fields"]
    assert op["before"]["setup"] is None and set(op["before"]) == set(op["fields"])


def test_set_serial_path_targets_console_server_port(full):
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"]["RawSerialPort"]["port"] = "/dev/serial/by-id/new-if01"
    [p] = by_kind(run(full, cfg), "set-serial-path")
    assert p.ops == [
        {
            "op": "set_custom_field",
            "model": "dcim.consoleserverport",
            "id": 412,
            "field": "labgrid_serial_path",
            "before": full["connections"]["uart"]["serial_path"],
            "after": "/dev/serial/by-id/new-if01",
        }
    ]
    assert p.applicable


def test_set_ip(full):
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"]["NetworkService"]["address"] = "10.0.0.99"
    [p] = by_kind(run(full, cfg), "set-ip")
    assert p.ops == [
        {"op": "set_primary_ip", "id": 42, "before": "192.0.2.157", "after": "10.0.0.99/22"}
    ]
    cfg.groups["ZCU102_AD9081"]["NetworkService"]["address"] = "board.local"
    assert by_kind(run(full, cfg), "set-ip") == []
    assert by_kind(run(full, sdmux_config()), "set-ip") == []


def test_missing_connections(sparse):
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"]["XilinxDeviceJTAG"] = {"cls": "XilinxDeviceJTAG", "root_target": 1}
    props = by_kind(run(sparse, cfg), "missing-connection")
    assert {p.found["kind"] for p in props} == {"sd", "jtag"}
    assert all(not p.applicable and p.ops == [] for p in props)
    assert "/dev/sg0" in next(p for p in props if p.found["kind"] == "sd").summary


def test_nothing_to_propose_when_in_agreement(full):
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"]["RawSerialPort"]["port"] = full["connections"]["uart"][
        "serial_path"
    ]
    assert run(full, cfg) == []


def test_fingerprint_stable_across_runs(sparse):
    a = [p.fingerprint for p in run(sparse, sdmux_config())]
    b = [p.fingerprint for p in run(copy.deepcopy(sparse), sdmux_config())]
    assert a == b and len(set(a)) == len(a)
    assert all(len(f) == 64 and f == f.lower() for f in a)


def test_fingerprint_ignores_secret_values():
    def prop(secret):
        return Proposal("b", "k", "s", found={"password": secret}, ops=[{"x": {"token": secret}}])

    assert prop("one").fingerprint == prop("two").fingerprint


def test_proposals_carry_no_secrets(sparse):
    props = run(sparse, sdmux_config("hunter2"))
    assert props
    assert "hunter2" not in json.dumps([p.payload() for p in props])


def test_payload_shape(sparse):
    p = run(sparse, sdmux_config())[0]
    assert list(p.payload()) == [
        "board",
        "kind",
        "fingerprint",
        "summary",
        "found",
        "netbox",
        "ops",
        "applicable",
    ]


@pytest.mark.skipif(not os.environ.get("NETBOX_DUT_REPO"), reason="NETBOX_DUT_REPO not set")
def test_ops_pass_netbox_validator(full, sparse):
    path = Path(os.environ["NETBOX_DUT_REPO"]) / "netbox_dut" / "proposals.py"
    mod_spec = importlib.util.spec_from_file_location("netbox_dut_proposals", path)
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"]["RawSerialPort"]["port"] = "/dev/serial/by-id/other"
    cfg.groups["ZCU102_AD9081"]["NetworkService"]["address"] = "10.0.0.99"
    props = run(sparse, cfg) + run(full, cfg)
    applicable = [p for p in props if p.applicable]
    assert {p.kind for p in applicable} >= {"adopt", "set-field", "set-serial-path", "set-ip"}
    for p in applicable:
        assert mod.validate_ops(p.ops) == [], p.kind


def test_secret_keys_never_reach_board_fields(sparse):
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"]["XilinxDeviceJTAG"] = {
        "cls": "XilinxDeviceJTAG",
        "root_target": 1,
        "api_token": "x",
    }
    props = run(sparse, cfg, tags={**TAGS, "api_token": "x", "my-secret": "y"})
    [adopt] = by_kind(props, "adopt")
    assert adopt.applicable
    f = adopt.ops[0]["fields"]
    assert f["extra_tags"] == {"hdl-config": "m8_l4_vcxo122p88"}
    assert f["template_vars"] == {"root_target": 1}
    assert "<redacted>" not in json.dumps(adopt.payload())


def test_ipv6_address_gives_no_set_ip(full):
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"]["NetworkService"]["address"] = "fd00::99"
    assert by_kind(run(full, cfg), "set-ip") == []


# --- fill-template-vars: hand-only values reach NetBox before a board is managed ---


def _hand(spec, resources=None):
    """A deployed config for ``spec`` carrying extra hand-only resources."""
    cfg = sdmux_config()
    cfg.groups["ZCU102_AD9081"].update(resources or {})
    return cfg


def _fill(props):
    found = by_kind(props, "fill-template-vars")
    assert len(found) <= 1
    return found[0] if found else None


def test_hand_xsdb_path_proposed_as_template_var(full):
    full["board_record"]["template_vars"] = {"root_target": 2}
    cfg = _hand(
        full,
        {
            "XilinxVivadoTool": {
                "cls": "XilinxVivadoTool",
                "vivado_path": "/tools/Xilinx/2025.1/Vivado",
                "xsdb_path": "/opt/Xilinx/Vitis/bin/xsdb",
                "version": "2023.2",
            },
            "TFTPServerResource": {"cls": "TFTPServerResource", "root": "/srv/tftp"},
        },
    )
    prop = _fill(run(full, cfg))
    assert prop is not None and prop.applicable
    (op,) = prop.ops
    assert op["op"] == "set_board" and op["board"] == "mini2"
    # the whole dict is proposed: set_board replaces template_vars, so root_target stays
    assert op["fields"]["template_vars"] == {
        "root_target": 2,
        "vivado_path": "/tools/Xilinx/2025.1/Vivado",
        "xsdb_path": "/opt/Xilinx/Vitis/bin/xsdb",
        "vivado_version": "2023.2",
        "tftp_root": "/srv/tftp",
    }
    assert op["before"] == {"template_vars": {"root_target": 2}}
    # idempotent
    assert _fill(run(full, cfg)).fingerprint == prop.fingerprint


def test_hand_version_equal_to_scanned_install_is_still_proposed(full):
    # The render no longer scan-fills vivado_version, so a hand version that matches the
    # scanned install must reach NetBox as a template var like any other hand-only value.
    vivado = "/tools/Xilinx/2025.1/Vivado"
    cfg = _hand(
        full,
        {
            "XilinxVivadoTool": {
                "cls": "XilinxVivadoTool",
                "vivado_path": vivado,
                "version": "2025.1",
            }
        },
    )
    hw = HostHardware(vivado=(VivadoInstall(vivado, True),))
    place = {"name": "mini2", "tags": dict(TAGS)}
    props = proposals_for(
        "mini2", full, cfg, ["ZCU102_AD9081"], place, SETUPS, "mini2-host", CONFIGS, hw
    )
    prop = _fill(props)
    assert prop is not None
    (op,) = prop.ops
    assert op["fields"]["template_vars"]["vivado_version"] == "2025.1"


def test_ha_delay_proposed_on_plug(full):
    cfg = _hand(full, {"HomeAssistantOutlet": {"cls": "HomeAssistantOutlet", "delay": 8.0}})
    prop = _fill(run(full, cfg))
    assert prop is not None
    (op,) = prop.ops
    assert op == {
        "op": "set_custom_field",
        "model": "dcim.device",
        "id": 21,
        "field": "labgrid_power",
        "before": {"type": "homeassistant", "entity_id": "switch.lab_outlet_4"},
        "after": {"type": "homeassistant", "entity_id": "switch.lab_outlet_4", "delay": 8.0},
    }


def test_ha_delay_equal_to_default_is_not_proposed(full):
    cfg = _hand(full, {"HomeAssistantOutlet": {"cls": "HomeAssistantOutlet", "delay": 5.0}})
    assert _fill(run(full, cfg)) is None


def test_board_location_proposed_from_place(full):
    full["board_record"]["extra_tags"] = {"hdl-config": "m8_l4_vcxo122p88"}
    tags = {**TAGS, "board-location": "washington"}
    prop = _fill(run(full, sdmux_config(), tags=tags))
    assert prop is not None
    (op,) = prop.ops
    assert op["fields"] == {
        "extra_tags": {"hdl-config": "m8_l4_vcxo122p88", "board-location": "washington"}
    }
    assert op["before"] == {"extra_tags": {"hdl-config": "m8_l4_vcxo122p88"}}


def test_managed_board_gets_no_fill_proposal(full):
    full["managed"] = True
    cfg = _hand(full, {"TFTPServerResource": {"cls": "TFTPServerResource", "root": "/srv/tftp"}})
    assert _fill(run(full, cfg)) is None


def test_no_proposal_when_render_already_matches(full):
    assert _fill(run(full, sdmux_config())) is None


def test_fill_never_proposes_secret_keyed_values(full):
    cfg = _hand(
        full,
        {
            "TFTPServerResource": {
                "cls": "TFTPServerResource",
                "root": "/srv/tftp",
                "token": "planted-secret-value",
            }
        },
    )
    prop = _fill(run(full, cfg))
    assert "token" not in json.dumps(prop.ops)
    assert "planted-secret-value" not in json.dumps(prop.ops)
    assert "planted-secret-value" not in json.dumps(prop.payload())
    assert "planted-secret-value" not in json.dumps([prop.summary, prop.found, prop.netbox])


@pytest.mark.skipif(not os.environ.get("NETBOX_DUT_REPO"), reason="NETBOX_DUT_REPO not set")
def test_fill_ops_pass_netbox_validator(full):
    path = Path(os.environ["NETBOX_DUT_REPO"]) / "netbox_dut" / "proposals.py"
    mod_spec = importlib.util.spec_from_file_location("netbox_dut_proposals2", path)
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    cfg = _hand(full, {"HomeAssistantOutlet": {"cls": "HomeAssistantOutlet", "delay": 8.0}})
    tags = {**TAGS, "board-location": "washington"}
    prop = _fill(run(full, cfg, tags=tags))
    assert len(prop.ops) == 2 and mod.validate_ops(prop.ops) == []


def test_applied_proposal_is_not_repeated(full):
    cfg = _hand(
        full,
        {
            "TFTPServerResource": {"cls": "TFTPServerResource", "root": "/srv/tftp"},
            "HomeAssistantOutlet": {"cls": "HomeAssistantOutlet", "delay": 8.0},
        },
    )
    tags = {**TAGS, "board-location": "washington"}
    prop = _fill(run(full, cfg, tags=tags))
    for op in prop.ops:  # what applying them leaves in NetBox
        if op["op"] == "set_board":
            full["board_record"].update(op["fields"])
        else:
            full["connections"]["power"][0]["settings"] = op["after"]
    assert _fill(run(full, cfg, tags=tags)) is None


def test_delay_summary_names_the_power_device_and_before(full):
    cfg = _hand(full, {"HomeAssistantOutlet": {"cls": "HomeAssistantOutlet", "delay": 8.0}})
    prop = _fill(run(full, cfg))
    assert "pdu-homeassistant" in prop.summary and "every outlet" in prop.summary
    assert prop.netbox["delay"] == "unset"
    full["connections"]["power"][0]["settings"]["delay"] = 3.0
    assert _fill(run(full, cfg)).netbox["delay"] == 3.0
