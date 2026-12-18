"""Unit tests for the BootVersalJTAG strategy and the Versal boot-mode driver helpers."""

from unittest.mock import MagicMock

import pytest
from labgrid.driver.exception import ExecutionError
from labgrid.strategy import StrategyError

from adi_lg_plugins.drivers.xilinxjtagdriver import XilinxJTAGDriver
from adi_lg_plugins.strategies.bootversaljtag import BootVersalJTAG, Status


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(
        "adi_lg_plugins.strategies.bootversaljtag.time.sleep", lambda *_a, **_kw: None
    )


def _make_strategy(**overrides):
    target = MagicMock()
    target.bind.side_effect = lambda item: setattr(item, "target", target)
    s = BootVersalJTAG(target, "boot_versal")
    s.power = MagicMock()
    s.jtag = MagicMock()
    s.shell = MagicMock()
    s.ssh = None
    for k, v in overrides.items():
        setattr(s, k, v)
    return s


def test_booted_requests_sd0_with_reset_and_watches_console():
    s = _make_strategy()
    s.transition("booted")
    s.jtag.wait_versal_jtag.assert_called_once()
    s.jtag.set_versal_boot_mode.assert_called_once_with(
        "sd0", reset=True, jtag_url="TCP:127.0.0.1:3121"
    )
    s.shell.console.expect.assert_called_once_with("login:", timeout=240)
    assert s.status == Status.booted


def test_console_is_opened_before_the_reset_without_logging_in():
    s = _make_strategy()
    order = []
    s.target.activate.side_effect = lambda item: order.append(("activate", item))
    s.jtag.set_versal_boot_mode.side_effect = lambda *a, **k: order.append(("mode", None))
    s.transition("booted")
    assert s.shell.bypass_login is True
    shell_idx = order.index(("activate", s.shell))
    assert shell_idx < order.index(("mode", None))


def test_failed_boot_is_retried_from_a_power_cycle_then_parks_in_jtag_mode():
    s = _make_strategy(boot_retries=1)
    s.shell.console.expect.side_effect = TimeoutError("no marker")
    with pytest.raises(StrategyError):
        s.transition("booted")
    assert s.power.off.call_count == 2 and s.power.on.call_count == 2
    modes = [c.args[0] for c in s.jtag.set_versal_boot_mode.call_args_list]
    assert modes == ["sd0", "sd0", "jtag"]
    assert s.jtag.set_versal_boot_mode.call_args_list[-1].kwargs["reset"] is True
    assert s.status == Status.recovery


def test_second_attempt_can_succeed():
    s = _make_strategy(boot_retries=1)
    s.shell.console.expect.side_effect = [TimeoutError("no marker"), (0, b"", b"", b"")]
    s.transition("booted")
    assert s.status == Status.booted
    modes = [c.args[0] for c in s.jtag.set_versal_boot_mode.call_args_list]
    assert modes == ["sd0", "sd0"]


def test_shell_logs_in_after_boot():
    s = _make_strategy()
    s.transition("shell")
    assert s.shell.bypass_login is False
    assert s.status == Status.shell


def test_recovery_state_requests_jtag_mode():
    s = _make_strategy()
    s.transition("recovery")
    s.jtag.set_versal_boot_mode.assert_called_once_with(
        "jtag", reset=True, jtag_url="TCP:127.0.0.1:3121"
    )
    assert s.status == Status.recovery


def test_unknown_is_not_a_target_state():
    s = _make_strategy()
    with pytest.raises(StrategyError):
        s.transition("unknown")


# ---- staging over SSH ----------------------------------------------------------


def _staging_strategy(tmp_path, **overrides):
    files = {}
    for name in ("BOOT.BIN", "Image", "tetra.dtb"):
        f = tmp_path / name
        f.write_bytes(b"x")
        files[name] = str(f)
    kwargs = {
        "local_boot_bin": files["BOOT.BIN"],
        "local_kernel": files["Image"],
        "local_device_tree": files["tetra.dtb"],
        **overrides,
    }
    s = _make_strategy(**kwargs)
    s.ssh = MagicMock()
    return s, files


def test_staging_installs_files_then_reboots_into_them(tmp_path):
    s, files = _staging_strategy(tmp_path)
    s.transition("booted")
    puts = [c.args for c in s.ssh.put.call_args_list]
    assert puts == [
        (files["BOOT.BIN"], "/boot/BOOT.BIN.new"),
        (files["Image"], "/boot/Image.new"),
        (files["tetra.dtb"], "/boot/system.dtb.new"),
    ]
    cmds = [c.args[0] for c in s.ssh.run_check.call_args_list]
    assert cmds == [
        "mv -f '/boot/BOOT.BIN.new' '/boot/BOOT.BIN'",
        "mv -f '/boot/Image.new' '/boot/Image'",
        "mv -f '/boot/system.dtb.new' '/boot/system.dtb'",
        "sync",
    ]
    assert s.jtag.set_versal_boot_mode.call_count == 2
    assert s.status == Status.booted


def test_no_staging_without_files():
    s = _make_strategy()
    s.ssh = MagicMock()
    s.transition("booted")
    s.ssh.put.assert_not_called()
    assert s.jtag.set_versal_boot_mode.call_count == 1


def test_missing_local_file_is_an_error(tmp_path):
    s, _ = _staging_strategy(tmp_path, local_kernel=str(tmp_path / "absent"))
    with pytest.raises(StrategyError, match="does not exist"):
        s.transition("booted")
    s.ssh.put.assert_not_called()


def test_staging_requires_ssh_binding(tmp_path):
    s, _ = _staging_strategy(tmp_path)
    s.ssh = None
    with pytest.raises(StrategyError, match="ssh"):
        s.transition("booted")


def test_env_vars_configure_staging(monkeypatch):
    monkeypatch.setenv("LG_SM_BITSTREAM", "/a/BOOT.BIN")
    monkeypatch.setenv("LG_SM_KERNEL", "/a/Image")
    monkeypatch.setenv("LG_SM_DT", "/a/x.dtb")
    monkeypatch.setenv("LG_SM_STAGE_TIMEOUT", "30")
    s = _make_strategy()
    assert s._stage_files() == [
        ("/a/BOOT.BIN", "BOOT.BIN"),
        ("/a/Image", "Image"),
        ("/a/x.dtb", "system.dtb"),
    ]
    assert s.stage_timeout == 30


# ---- driver helpers ------------------------------------------------------------


def _driver(stdout="", stderr="", rc=0):
    d = XilinxJTAGDriver.__new__(XilinxJTAGDriver)
    d.logger = MagicMock()
    d._run_xsdb = MagicMock(return_value=(stdout, stderr, rc))
    return d


def test_boot_mode_codes():
    assert XilinxJTAGDriver.versal_boot_mode_value("JTAG") == 0
    assert XilinxJTAGDriver.versal_boot_mode_value("sd0") == 3
    assert XilinxJTAGDriver.versal_boot_mode_value(0xA) == 0xA
    for bad in ("nope", 16, -1, None):
        with pytest.raises(ValueError):
            XilinxJTAGDriver.versal_boot_mode_value(bad)


def test_set_boot_mode_writes_use_alt_and_alt_mode_and_checks_readback():
    d = _driver(stdout="READBACK=0x00003103\n")
    assert d.set_versal_boot_mode.__wrapped__(d, "sd0") == 0x3100
    tcl = d._run_xsdb.call_args.args[0]
    assert "mwr -force 0xF1260200 0x00003100" in tcl
    assert "rst -system" not in tcl


def test_set_boot_mode_with_reset_adds_system_reset():
    d = _driver(stdout="READBACK=0x00000100\n")
    d.set_versal_boot_mode.__wrapped__(d, "jtag", reset=True)
    assert "rst -system" in d._run_xsdb.call_args.args[0]


def test_set_boot_mode_fails_on_readback_mismatch():
    d = _driver(stdout="READBACK=0x00000003\n")
    with pytest.raises(ExecutionError):
        d.set_versal_boot_mode.__wrapped__(d, "sd0")


def test_get_boot_mode_decodes_fields():
    d = _driver(stdout="BOOTMODE=0x00003103\n")
    assert d.get_versal_boot_mode.__wrapped__(d) == {
        "raw": 0x3103,
        "pin_mode": 3,
        "use_alt": True,
        "alt_mode": 3,
    }


def test_register_reads_are_printed_in_hex_not_xsdb_decimal():
    # "mrd -value" prints decimal; parsing "256" as hex once reported 0x256 for 0x100.
    d = _driver(stdout="READBACK=0x00000100\n")
    d.set_versal_boot_mode.__wrapped__(d, "jtag")
    assert "format 0x%08X" in d._run_xsdb.call_args.args[0]
    d = _driver(stdout="BOOTMODE=0x00000100\n")
    assert d.get_versal_boot_mode.__wrapped__(d)["alt_mode"] == 0
    assert "format 0x%08X" in d._run_xsdb.call_args.args[0]


def test_decimal_register_output_is_rejected_not_misread():
    d = _driver(stdout="READBACK=256\n")
    with pytest.raises(ExecutionError):
        d.set_versal_boot_mode.__wrapped__(d, "jtag")


# ---- board address discovery ---------------------------------------------------


def _iface(addr):
    import ipaddress

    return [ipaddress.ip_interface(addr)]


def test_ssh_address_follows_the_dhcp_lease_after_boot():
    s = _make_strategy()
    s.ssh = MagicMock()
    s.ssh.networkservice.address = "10.135.10.52"
    s.shell.get_ip_addresses.return_value = _iface("10.135.10.152/24")
    s.transition("booted")
    assert s.ssh.networkservice.address == "10.135.10.152"
    # The console is logged in for the lookup only, then closed for the next reset.
    assert s.shell.bypass_login is False
    s.target.deactivate.assert_any_call(s.ssh)


def test_discover_ip_can_be_turned_off_for_fixed_addresses():
    s = _make_strategy(discover_ip=False)
    s.ssh = MagicMock()
    s.ssh.networkservice.address = "10.135.10.52"
    s.transition("booted")
    s.shell.get_ip_addresses.assert_not_called()
    assert s.ssh.networkservice.address == "10.135.10.52"


def test_no_address_lookup_without_an_ssh_binding():
    s = _make_strategy()
    s.transition("booted")
    s.shell.get_ip_addresses.assert_not_called()


def test_address_lookup_waits_for_dhcp():
    s = _make_strategy()
    s.ssh = MagicMock()
    s.shell.get_ip_addresses.side_effect = [
        ExecutionError("no default route"),
        [],
        _iface("10.135.10.7/24"),
    ]
    s.transition("booted")
    assert s.ssh.networkservice.address == "10.135.10.7"


def test_board_without_an_address_fails_the_boot_attempt(monkeypatch):
    s = _make_strategy(ip_timeout=0, boot_retries=0)
    s.ssh = MagicMock()
    s.shell.get_ip_addresses.return_value = []
    with pytest.raises(StrategyError, match="no IP address"):
        s.transition("booted")


def test_staging_uses_the_address_found_before_and_after_the_reboot(tmp_path):
    s, _ = _staging_strategy(tmp_path)
    s.ssh.networkservice.address = "10.135.10.52"
    seen = []
    s.shell.get_ip_addresses.side_effect = [_iface("10.135.10.152/24"), _iface("10.135.10.153/24")]
    s.ssh.put.side_effect = lambda *a, **k: seen.append(s.ssh.networkservice.address)
    s.transition("booted")
    assert set(seen) == {"10.135.10.152"}  # staged over the first lease
    assert s.ssh.networkservice.address == "10.135.10.153"  # tests use the second


def test_ssh_address_survives_a_poll_of_a_coordinator_resource():
    # RemotePlaceManager.poll() re-applies every attribute from the resource's remote
    # entry; a lookup result kept only on the resource would be overwritten at once.
    from types import SimpleNamespace

    s = _make_strategy()
    s.ssh = MagicMock()
    entry = SimpleNamespace(data={"params": {"address": "10.135.10.52", "username": "root"}})
    s.ssh.networkservice = SimpleNamespace(address="10.135.10.52", _remote_entry=entry)
    s.shell.get_ip_addresses.return_value = _iface("10.135.10.153/24")
    s.transition("booted")
    assert s.ssh.networkservice.address == "10.135.10.153"
    assert entry.data["params"]["address"] == "10.135.10.153"
    assert entry.data["params"]["username"] == "root"


def test_soft_off_powers_the_board_down_like_powered_off():
    s = _make_strategy()
    s.transition("shell")
    s.power.off.reset_mock()
    s.transition("soft_off")
    s.power.off.assert_called_once_with()
    assert s.status == Status.soft_off
