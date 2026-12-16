"""Unit tests for the env-yaml generator — pure function, no FastAPI."""

import pytest
import yaml

from app.env_gen import generate_env_yaml
from app.models import PlaceModel, ResourceMatchModel, ResourceModel


def _place(name="test", matches=None):
    return PlaceModel(
        name=name,
        matches=matches or [ResourceMatchModel(exporter="lab", group="tlab", cls="*")],
    )


def _res(cls, name=None, params=None):
    return ResourceModel(
        exporter="lab",
        group="tlab",
        cls=cls,
        name=name or cls,
        params=params or {},
        avail=True,
    )


SOC_RESOURCES = [
    _res("NetworkSerialPort"),
    _res("VesyncOutlet"),
    _res("NetworkUSBSDMuxDevice"),
    _res("NetworkUSBMassStorage", params={"path": "/dev/disk/by-partuuid/a22286d2-01"}),
    _res("KuiperRelease"),
]

FABRIC_RESOURCES = [
    _res("NetworkSerialPort"),
    _res("VesyncOutlet"),
    _res("XilinxDeviceJTAG"),
    _res("XilinxVivadoTool"),
]

# SSH-boot variant: NetworkService + power outlet + Kuiper, no SD-mux/mass-storage.
SOC_SSH_RESOURCES = [
    _res("NetworkSerialPort"),
    _res("NetworkService", params={"address": "10.0.0.50", "username": "root"}),
    _res("HomeAssistantOutlet"),
    _res("KuiperRelease"),
]

SERIAL_ONLY = [_res("NetworkSerialPort")]


class TestShellTier:
    def test_contains_only_remote_place_and_shell_drivers(self):
        out = generate_env_yaml(_place(), SOC_RESOURCES, "shell")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "SerialDriver" in drivers
        assert "ADIShellDriver" in drivers
        assert len(drivers) == 2
        assert doc["targets"]["main"]["resources"]["RemotePlace"]["name"] == "test"

    def test_no_strategy_block(self):
        out = generate_env_yaml(_place(), SOC_RESOURCES, "shell")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootFPGASoC" not in drivers
        assert "BootFabric" not in drivers


class TestDriversTier:
    def test_one_driver_per_resource_kind(self):
        out = generate_env_yaml(_place(), SOC_RESOURCES, "drivers")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "SerialDriver" in drivers
        assert "ADIShellDriver" in drivers
        assert "VesyncPowerDriver" in drivers
        assert "USBSDMuxDriver" in drivers
        assert "MassStorageDriver" in drivers
        assert "KuiperDLDriver" in drivers

    def test_no_strategy(self):
        out = generate_env_yaml(_place(), SOC_RESOURCES, "drivers")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootFPGASoC" not in drivers

    def test_mass_storage_picks_up_partition_from_params(self):
        out = generate_env_yaml(_place(), SOC_RESOURCES, "drivers")
        doc = yaml.safe_load(out)
        ms = doc["targets"]["main"]["drivers"]["MassStorageDriver"]
        assert ms["partition"] == "/dev/disk/by-partuuid/a22286d2-01"


class TestBootTierSoC:
    def test_infers_boot_fpga_soc(self):
        out = generate_env_yaml(_place(), SOC_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootFPGASoC" in drivers
        assert drivers["BootFPGASoC"]["reached_linux_marker"] == "analog"
        assert drivers["BootFPGASoC"]["wait_for_linux_prompt_timeout"] == 180

    def test_shell_defaults_for_soc(self):
        out = generate_env_yaml(_place(), SOC_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        shell = doc["targets"]["main"]["drivers"]["ADIShellDriver"]
        assert shell["login_prompt"] == "analog login: "
        assert shell["prompt"] == "root@.*"


class TestBootTierSoCSSH:
    def test_infers_boot_fpga_soc_ssh(self):
        out = generate_env_yaml(_place(), SOC_SSH_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootFPGASoCSSH" in drivers
        assert "BootFPGASoC" not in drivers
        assert drivers["BootFPGASoCSSH"]["reached_linux_marker"] == "analog"

    def test_includes_ssh_and_power_drivers(self):
        out = generate_env_yaml(_place(), SOC_SSH_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        # Strategy bindings: power (PowerProtocol), shell (ADIShellDriver),
        # ssh (SSHDriver), kuiper (KuiperDLDriver).
        assert "SSHDriver" in drivers
        assert "HomeAssistantPowerDriver" in drivers
        assert "KuiperDLDriver" in drivers
        assert "ADIShellDriver" in drivers

    def test_shell_defaults_for_soc_ssh(self):
        out = generate_env_yaml(_place(), SOC_SSH_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        shell = doc["targets"]["main"]["drivers"]["ADIShellDriver"]
        assert shell["login_prompt"] == "analog login: "
        assert shell["prompt"] == "root@.*"


class TestBootTierFabric:
    def test_infers_boot_fabric(self):
        out = generate_env_yaml(_place(), FABRIC_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootFabric" in drivers
        assert drivers["BootFabric"]["reached_boot_marker"] == "login:"
        assert drivers["BootFabric"]["trigger_dhcp_reset"] is True

    def test_shell_defaults_for_fabric(self):
        out = generate_env_yaml(_place(), FABRIC_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        shell = doc["targets"]["main"]["drivers"]["ADIShellDriver"]
        assert shell["login_prompt"] == "buildroot login: "
        assert shell["prompt"] == "#.*"


class TestBootTierNoStrategy:
    def test_falls_back_to_drivers_with_comment(self):
        out = generate_env_yaml(_place(), SERIAL_ONLY, "boot")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootFPGASoC" not in drivers
        assert "BootFabric" not in drivers
        assert "# No boot strategy" in out

    def test_shell_defaults_when_no_strategy(self):
        out = generate_env_yaml(_place(), SERIAL_ONLY, "boot")
        doc = yaml.safe_load(out)
        shell = doc["targets"]["main"]["drivers"]["ADIShellDriver"]
        assert shell["login_prompt"] == "login: "


class TestEdgeCases:
    def test_no_resources_returns_minimal(self):
        out = generate_env_yaml(_place(), [], "shell")
        doc = yaml.safe_load(out)
        assert doc["targets"]["main"]["resources"]["RemotePlace"]["name"] == "test"
        drivers = doc["targets"]["main"]["drivers"]
        assert "SerialDriver" in drivers
        assert "ADIShellDriver" in drivers

    def test_invalid_tier_raises(self):
        with pytest.raises(ValueError, match="tier"):
            generate_env_yaml(_place(), [], "bogus")


class TestInferStrategy:
    def test_soc_when_kuiper_mass_sdmux_all_present(self):
        from app.env_gen import infer_strategy

        assert (
            infer_strategy({"KuiperRelease", "NetworkUSBMassStorage", "NetworkUSBSDMuxDevice"})
            == "BootFPGASoC"
        )

    def test_fabric_when_jtag_and_vivado_present(self):
        from app.env_gen import infer_strategy

        assert infer_strategy({"XilinxDeviceJTAG", "XilinxVivadoTool"}) == "BootFabric"

    def test_zynq7000_jtag_recovery_when_kuiper_jtag_vivado_tftp(self):
        """bq-style: Zynq-7000 boards staged for JTAG-bootstrap + SD-boot
        must take precedence over the bare JTAG+Vivado → BootFabric rule."""
        from app.env_gen import infer_strategy

        classes = {
            "KuiperRelease",
            "XilinxDeviceJTAG",
            "XilinxVivadoTool",
            "TFTPServerResource",
        }
        assert infer_strategy(classes) == "BootZynq7000JTAGRecovery"

    def test_none_when_no_pattern_matches(self):
        from app.env_gen import infer_strategy

        assert infer_strategy({"NetworkSerialPort", "VesyncOutlet"}) is None


class TestResolveStrategy:
    def test_tag_wins_over_inference(self):
        """An explicit `boot-strategy` place tag must override the
        resource-shape heuristic — operators need a way to pin a
        strategy for boards where inference is wrong or ambiguous."""
        from app.env_gen import resolve_strategy

        # Resources alone would infer BootFabric (jtag+vivado).
        classes = {"XilinxDeviceJTAG", "XilinxVivadoTool"}
        assert (
            resolve_strategy({"boot-strategy": "BootZynq7000JTAGRecovery"}, classes)
            == "BootZynq7000JTAGRecovery"
        )

    def test_unknown_tag_falls_through_to_inference(self):
        """A typoed/unknown strategy name must not leak into the env yaml."""
        from app.env_gen import resolve_strategy

        classes = {"XilinxDeviceJTAG", "XilinxVivadoTool"}
        assert resolve_strategy({"boot-strategy": "NopeNotReal"}, classes) == "BootFabric"

    def test_missing_tag_uses_inference(self):
        from app.env_gen import resolve_strategy

        assert (
            resolve_strategy(
                {},
                {"KuiperRelease", "NetworkUSBMassStorage", "NetworkUSBSDMuxDevice"},
            )
            == "BootFPGASoC"
        )


class TestBootTierZynq7000Recovery:
    """End-to-end: bq-style place generates a BootZynq7000JTAGRecovery boot
    yaml that ships with the conventional path defaults so the consumer can
    transition('shell') without further patching for the canonical layout."""

    _BQ_RESOURCES = [
        _res("NetworkSerialPort"),
        _res("HomeAssistantOutlet"),
        _res("KuiperRelease"),
        _res("XilinxDeviceJTAG"),
        _res("XilinxVivadoTool"),
        _res("TFTPServerResource"),
    ]

    def test_tag_pins_strategy(self):
        place = PlaceModel(
            name="bq",
            tags={"boot-strategy": "BootZynq7000JTAGRecovery"},
            matches=[ResourceMatchModel(exporter="lab", group="tlab", cls="*")],
        )
        out = generate_env_yaml(place, self._BQ_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootZynq7000JTAGRecovery" in drivers
        # Strategy block carries the conventional zc706 path defaults.
        cfg = drivers["BootZynq7000JTAGRecovery"]
        assert cfg["uboot_prompt"] == "Zynq>.*"
        assert cfg["recovery_kernel"] == "uImage"
        assert cfg["jtag_bootstrap_retries"] == 1

    def test_inferred_when_tag_absent(self):
        place = PlaceModel(
            name="bq",
            matches=[ResourceMatchModel(exporter="lab", group="tlab", cls="*")],
        )
        out = generate_env_yaml(place, self._BQ_RESOURCES, "boot")
        doc = yaml.safe_load(out)
        drivers = doc["targets"]["main"]["drivers"]
        assert "BootZynq7000JTAGRecovery" in drivers
        assert "BootFabric" not in drivers


def test_bootnoosjtag_default_banner_is_successfully_initialized():
    from app.env_gen import STRATEGY_CONFIGS

    assert STRATEGY_CONFIGS["BootNoOSJTAG"]["boot_marker"] == "Successfully initialized"


# ---------- two-console places (VPK180: system controller + Versal) ---------

VPK180_RESOURCES = [
    _res("NetworkSerialPort", name="sc-port"),
    _res("NetworkSerialPort", name="target-port"),
    _res("NetworkService", params={"address": "10.0.0.83", "username": "root"}),
    _res("HomeAssistantOutlet"),
]


def _vpk180_place():
    p = _place(name="vpk180")
    p.tags = {"boot-strategy": "BootVPK180", "carrier": "vpk180", "daughter-board": "ad9081"}
    return p


def _named(drivers):
    """[(cls, name)] for a list-form driver section."""
    return [(cls, cfg.get("name")) for d in drivers for cls, cfg in d.items()]


class TestDualConsole:
    def test_shell_tier_emits_two_named_consoles(self):
        doc = yaml.safe_load(generate_env_yaml(_vpk180_place(), VPK180_RESOURCES, "shell"))
        drivers = doc["targets"]["main"]["drivers"]
        assert _named(drivers) == [
            ("SerialDriver", "sc-console"),
            ("ADIShellDriver", "sc_shell"),
            ("SerialDriver", "target-console"),
            ("ADIShellDriver", "target_shell"),
        ]
        assert drivers[0]["SerialDriver"]["bindings"] == {"port": "sc-port"}
        assert drivers[2]["SerialDriver"]["bindings"] == {"port": "target-port"}
        assert drivers[3]["ADIShellDriver"]["bindings"] == {"console": "target-console"}

    def test_boot_tier_binds_bootvpk180_with_power_but_no_cycling(self):
        doc = yaml.safe_load(generate_env_yaml(_vpk180_place(), VPK180_RESOURCES, "boot"))
        drivers = doc["targets"]["main"]["drivers"]
        classes = [cls for cls, _ in _named(drivers)]
        assert classes[-1] == "BootVPK180"
        # The outlet only switches the board on/off; boots reset via the SC.
        assert "HomeAssistantPowerDriver" in classes
        assert "SSHDriver" in classes
        strat = drivers[-1]["BootVPK180"]
        assert strat["power_cycle"] is False
        assert strat["bindings"] == {"sc_shell": "sc_shell", "target_shell": "target_shell"}
        assert strat["sc_commands"] == ["sc_app -c setbootmode -t SD", "sc_app -c reset"]
        assert doc["targets"]["main"]["features"] == ["ad9081", "vpk180"]

    def test_drivers_tier_keeps_power_for_manual_use(self):
        doc = yaml.safe_load(generate_env_yaml(_vpk180_place(), VPK180_RESOURCES, "drivers"))
        classes = [cls for cls, _ in _named(doc["targets"]["main"]["drivers"])]
        assert "HomeAssistantPowerDriver" in classes
        assert "BootVPK180" not in classes

    def test_single_console_place_keeps_dict_form(self):
        doc = yaml.safe_load(generate_env_yaml(_place(), SERIAL_ONLY, "shell"))
        assert isinstance(doc["targets"]["main"]["drivers"], dict)


@pytest.mark.parametrize("revision", ["reva", "revb", "revb1"])
def test_adsy1100_boot_environment_is_complete(revision):
    place = _place()
    place.tags = {"boot-strategy": "BootSelMap", "daughter-board": f"adsy1100-{revision}"}
    resources = [_res("NetworkSerialPort"), _res("NetworkService"), _res("HomeAssistantOutlet")]
    target = yaml.safe_load(generate_env_yaml(place, resources, "boot"))["targets"]["main"]
    assert target["resources"] == {"RemotePlace": {"name": place.name}}
    assert {
        "SerialDriver",
        "ADIShellDriver",
        "SSHDriver",
        "HomeAssistantPowerDriver",
        "BootSelMap",
    } <= target["drivers"].keys()
    assert target["drivers"]["BootSelMap"]["iio_jesd_driver_name"] == "axi-ad9084-rx-hpc"
    assert target["drivers"]["ADIShellDriver"]["login_prompt"] == "analog login: "


def test_selmap_parameters_are_managed_by_place_tags():
    place = _place()
    place.tags = {
        "boot-strategy": "BootSelMap",
        "boot-strategy-params": '{"ethernet_interface":"eth1","pre_load_commands":["echo prepare"]}',
    }
    resources = [_res("NetworkSerialPort"), _res("NetworkService"), _res("HomeAssistantOutlet")]
    target = yaml.safe_load(generate_env_yaml(place, resources, "boot"))["targets"]["main"]
    assert target["drivers"]["BootSelMap"]["ethernet_interface"] == "eth1"
    assert target["drivers"]["BootSelMap"]["pre_load_commands"] == ["echo prepare"]


@pytest.mark.parametrize("params", ["not json", "[]", '{"typo":true}'])
def test_invalid_selmap_parameters_fail_closed(params):
    place = _place()
    place.tags = {"boot-strategy": "BootSelMap", "boot-strategy-params": params}
    resources = [_res("NetworkSerialPort"), _res("NetworkService"), _res("HomeAssistantOutlet")]
    with pytest.raises(ValueError, match="boot-strategy-params"):
        generate_env_yaml(place, resources, "boot")


@pytest.mark.parametrize("missing", ["NetworkSerialPort", "NetworkService", "HomeAssistantOutlet"])
def test_selmap_missing_resource_fails_closed(missing):
    place = _place()
    place.tags = {"boot-strategy": "BootSelMap"}
    resources = [
        _res(cls)
        for cls in ["NetworkSerialPort", "NetworkService", "HomeAssistantOutlet"]
        if cls != missing
    ]
    with pytest.raises(ValueError, match="BootSelMap"):
        generate_env_yaml(place, resources, "boot")


def test_bootversaljtag_env_has_jtag_ssh_and_strategy():
    place = _place()
    place.tags = {"boot-strategy": "BootVersalJTAG"}
    resources = [
        _res("NetworkSerialPort"),
        _res("NetworkService"),
        _res("XilinxDeviceJTAG"),
        _res("HomeAssistantOutlet"),
    ]
    target = yaml.safe_load(generate_env_yaml(place, resources, "boot"))["targets"]["main"]
    drivers = target["drivers"]
    assert {
        "SerialDriver",
        "ADIShellDriver",
        "SSHDriver",
        "XilinxJTAGDriver",
        "HomeAssistantPowerDriver",
        "BootVersalJTAG",
    } <= drivers.keys()
    assert drivers["BootVersalJTAG"]["reached_linux_marker"] == "login:"
    assert drivers["ADIShellDriver"]["login_prompt"] == "login: "
