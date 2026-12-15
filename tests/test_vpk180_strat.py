"""Unit tests for the BootVPK180 strategy."""

from unittest.mock import MagicMock

import pytest
from labgrid.strategy import StrategyError

from adi_lg_plugins.strategies.bootvpk180 import BootVPK180, Status


def _make_strategy(**bindings):
    """Construct a BootVPK180 instance with all bindings explicitly set.

    Bypasses labgrid's normal binding-resolution machinery — the test is
    responsible for assigning every binding name (required + optional) on
    the instance. Pass MagicMock() for "binding present", None for "absent".
    """
    target = MagicMock()

    def bind(item):
        item.target = target

    target.bind.side_effect = bind

    strategy = BootVPK180(target, "bootvpk180")

    defaults = {
        "power": MagicMock(),
        "sc_shell": MagicMock(),
        "target_shell": MagicMock(),
        "sdmux": None,
        "mass_storage": None,
        "image_writer": None,
        "kuiper": None,
        "ssh": None,
    }
    defaults.update(bindings)
    for name, value in defaults.items():
        setattr(strategy, name, value)
    # A booting SC's console shows its login prompt straight away (index 0 of
    # the passive SC boot watch); tests override this to script the console.
    if isinstance(strategy.sc_shell, MagicMock):
        strategy.sc_shell.console.expect.return_value = (0, b"", None, b"")
    return strategy


# ---------- _select_update_path matrix ------------------------------------


def test_select_update_path_disabled_returns_none():
    s = _make_strategy()
    s.update_boot_files = False
    assert s._select_update_path() is None


def test_select_update_path_image_requires_full_stack():
    s = _make_strategy(sdmux=MagicMock(), mass_storage=MagicMock(), kuiper=MagicMock())
    s.update_image = True
    # image_writer missing → error
    with pytest.raises(StrategyError, match="image_writer"):
        s._select_update_path()


def test_select_update_path_boot_files_requires_kuiper():
    s = _make_strategy(sdmux=MagicMock(), mass_storage=MagicMock(), kuiper=None)
    s.update_boot_files = True
    with pytest.raises(StrategyError, match="kuiper"):
        s._select_update_path()


def test_select_update_path_boot_files_requires_a_path():
    s = _make_strategy(kuiper=MagicMock())
    s.update_boot_files = True
    with pytest.raises(StrategyError, match="sdmux.*ssh|ssh.*sdmux"):
        s._select_update_path()


def test_select_update_path_picks_sdmux():
    s = _make_strategy(sdmux=MagicMock(), mass_storage=MagicMock(), kuiper=MagicMock())
    s.update_boot_files = True
    assert s._select_update_path() == "sdmux"


def test_select_update_path_picks_ssh_when_sdmux_absent():
    s = _make_strategy(ssh=MagicMock(), kuiper=MagicMock())
    s.update_boot_files = True
    assert s._select_update_path() == "ssh"


def test_select_update_path_prefers_sdmux_when_both_present():
    s = _make_strategy(
        sdmux=MagicMock(), mass_storage=MagicMock(), ssh=MagicMock(), kuiper=MagicMock()
    )
    s.update_boot_files = True
    assert s._select_update_path() == "sdmux"


# ---------- SC alive phase ------------------------------------------------


def test_sc_alive_succeeds_first_try():
    s = _make_strategy()
    s._wait_for_sc_alive()
    s.target.activate.assert_called_with(s.sc_shell)
    assert [c.args[0] for c in s.target.activate.call_args_list].count(s.sc_shell) == 1


def test_sc_alive_retries_on_timeout_then_succeeds():
    s = _make_strategy()
    s.sc_login_retries = 1
    # First activation raises (login timeout); second succeeds.
    call_count = {"n": 0}

    def activate_side_effect(driver):
        if driver is s.sc_shell:
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise TimeoutError("SC silent")
        return None

    s.target.activate.side_effect = activate_side_effect
    s._wait_for_sc_alive()
    assert call_count["n"] == 2
    # cold-cycle hit power.off + power.on once between attempts
    s.power.off.assert_called_once()
    s.power.on.assert_called_once()


def test_sc_alive_exhausts_retries_then_raises():
    s = _make_strategy()
    s.sc_login_retries = 1

    def activate_side_effect(driver):
        if driver is s.sc_shell:
            raise TimeoutError("SC silent")

    s.target.activate.side_effect = activate_side_effect
    with pytest.raises(TimeoutError):
        s._wait_for_sc_alive()


# ---------- SC commands phase --------------------------------------------


def test_sc_commands_empty_is_noop():
    s = _make_strategy()
    s.sc_commands = []
    s._run_sc_commands()
    s.sc_shell.run_check.assert_not_called()


def test_sc_commands_run_in_order():
    s = _make_strategy()
    s.sc_commands = ["uname -a", "echo ready"]
    s._run_sc_commands()
    assert s.sc_shell.run_check.call_count == 2
    s.sc_shell.run_check.assert_any_call("uname -a", timeout=s.wait_for_sc_command_timeout)
    s.sc_shell.run_check.assert_any_call("echo ready", timeout=s.wait_for_sc_command_timeout)


def test_sc_commands_retry_cold_cycles_and_redoes_login():
    s = _make_strategy()
    s.sc_command_retries = 1
    s.sc_commands = ["uname -a"]

    # First run_check raises, second succeeds.
    s.sc_shell.run_check.side_effect = [RuntimeError("hung"), None]

    s._run_sc_commands()
    assert s.sc_shell.run_check.call_count == 2
    # cold-cycle ran exactly once between attempts
    s.power.off.assert_called_once()
    s.power.on.assert_called_once()
    # SC login was redone after cold-cycle
    activate_calls = [c.args[0] for c in s.target.activate.call_args_list if c.args]
    assert s.sc_shell in activate_calls


def test_sc_commands_exhaust_retries_raises():
    s = _make_strategy()
    s.sc_command_retries = 1
    s.sc_commands = ["uname -a"]
    s.sc_shell.run_check.side_effect = RuntimeError("perma-hung")
    with pytest.raises(RuntimeError):
        s._run_sc_commands()


# ---------- Versal kernel banner phase -----------------------------------


def test_versal_banner_happy_path():
    s = _make_strategy()
    s.target_shell.console.expect.return_value = (None, b"booting kernel\n", None, None)
    s._wait_for_versal_kernel()
    s.target_shell.console.expect.assert_called_once_with(
        s.kernel_banner_pattern, timeout=s.wait_for_kernel_banner_timeout
    )
    assert "booting kernel" in s.boot_log


def test_retry_defaults_are_three():
    """Per spec: SC-hang and Versal-not-reaching-Linux both default to
    3 cold-cycle retries so transient issues self-recover."""
    s = _make_strategy()
    assert s.sc_login_retries == 3
    assert s.sc_command_retries == 3
    assert s.kernel_banner_retries == 3


def test_versal_banner_phase_is_read_only():
    """Strategy must not write to the Versal UART during boot watch — that
    would interrupt U-Boot autoboot. Only console.expect() is allowed."""
    s = _make_strategy()
    s.target_shell.console.expect.return_value = (None, b"kernel\n", None, None)
    s._wait_for_versal_kernel()
    s.target_shell.console.sendline.assert_not_called()
    s.target_shell.console.write.assert_not_called()


def test_kernel_banner_pattern_is_configurable():
    """Pattern is overridable so users can pick something tighter than 'Linux'."""
    s = _make_strategy()
    s.kernel_banner_pattern = "Linux version"
    s.target_shell.console.expect.return_value = (None, b"", None, None)
    s._wait_for_versal_kernel()
    s.target_shell.console.expect.assert_called_once_with(
        "Linux version", timeout=s.wait_for_kernel_banner_timeout
    )


def test_versal_banner_zero_byte_silence_retries():
    s = _make_strategy()
    s.kernel_banner_retries = 1

    timeout_exc = TimeoutError("silent")
    # Simulate pexpect-style state: console._expect.before is empty bytes on first attempt.
    expect_state = MagicMock()
    expect_state.before = b""
    s.target_shell.console._expect = expect_state

    expect_calls = {"n": 0}

    def expect_side_effect(*args, **kwargs):
        expect_calls["n"] += 1
        if expect_calls["n"] == 1:
            raise timeout_exc
        return (None, b"now booting\n", None, None)

    s.target_shell.console.expect.side_effect = expect_side_effect
    s._wait_for_versal_kernel()
    assert expect_calls["n"] == 2
    s.power.off.assert_called_once()
    s.power.on.assert_called_once()


def test_versal_banner_retries_even_with_output_captured():
    """Versal SD boot is expected to reach Linux every time; any timeout
    (silent OR stuck-at-U-Boot-prompt) gets a cold-cycle retry until
    kernel_banner_retries is exhausted.
    """
    s = _make_strategy()
    s.kernel_banner_retries = 1  # one retry → 2 total attempts

    expect_state = MagicMock()
    expect_state.before = b"Versal U-Boot autoboot timeout, dropped to prompt\n"
    s.target_shell.console._expect = expect_state

    expect_calls = {"n": 0}

    def expect_side_effect(*args, **kwargs):
        expect_calls["n"] += 1
        if expect_calls["n"] == 1:
            # First attempt: timeout WITH output captured.
            raise TimeoutError("stuck at u-boot prompt")
        # Second attempt: succeeds.
        return (None, b"booting kernel\n", None, None)

    s.target_shell.console.expect.side_effect = expect_side_effect
    s._wait_for_versal_kernel()
    assert expect_calls["n"] == 2
    # cold-cycle ran between attempts
    s.power.off.assert_called_once()
    s.power.on.assert_called_once()


def test_versal_banner_exhausts_retries_then_raises():
    s = _make_strategy()
    s.kernel_banner_retries = 1  # 2 total attempts

    expect_state = MagicMock()
    expect_state.before = b"some output"
    s.target_shell.console._expect = expect_state
    s.target_shell.console.expect.side_effect = TimeoutError("permanent")

    with pytest.raises(TimeoutError):
        s._wait_for_versal_kernel()
    assert s.target_shell.console.expect.call_count == 2


# ---------- warm-boot path -----------------------------------------------


def test_warm_boot_default_is_enabled():
    s = _make_strategy()
    assert s.warm_boot_if_sc_alive is True


def test_sc_appears_alive_returns_true_when_prompt_matches():
    s = _make_strategy()
    s.sc_shell.prompt = r"\$ "
    s.sc_shell.console.expect.return_value = (None, b"alive$ ", None, None)
    assert s._sc_appears_alive() is True
    s.sc_shell.console.sendline.assert_called_once_with("")


def test_sc_appears_alive_returns_false_on_expect_timeout():
    s = _make_strategy()
    s.sc_shell.prompt = r"\$ "
    s.sc_shell.console.expect.side_effect = TimeoutError("silent")
    assert s._sc_appears_alive() is False


def test_sc_appears_alive_restores_bypass_login():
    s = _make_strategy()
    s.sc_shell.bypass_login = False
    s.sc_shell.prompt = r"\$ "
    s.sc_shell.console.expect.return_value = (None, b"$ ", None, None)
    s._sc_appears_alive()
    assert s.sc_shell.bypass_login is False


def test_booting_warm_path_skips_cold_cycle_when_sc_alive():
    """SC alive + no file-update → skip the off/sleep/on dance."""
    s = _make_strategy()
    # Make _sc_appears_alive return True without a real expect call.
    s._sc_appears_alive = lambda: True
    s.update_boot_files = False
    s.update_image = False

    s.transition(Status.booting)
    assert s.status == Status.booting
    # Warm path: no power.off, only an idempotent power.on
    s.power.off.assert_not_called()
    s.power.on.assert_called_once()


def test_booting_cold_cycle_when_warm_disabled():
    s = _make_strategy()
    s.warm_boot_if_sc_alive = False
    s._sc_appears_alive = lambda: True  # would otherwise trigger warm path
    s.transition(Status.booting)
    assert s.status == Status.booting
    s.power.off.assert_called_once()
    s.power.on.assert_called_once()


def test_booting_cold_cycle_when_sc_dead():
    s = _make_strategy()
    s._sc_appears_alive = lambda: False  # SC silent
    s.transition(Status.booting)
    assert s.status == Status.booting
    s.power.off.assert_called_once()


def test_booting_cold_cycle_when_update_boot_files():
    """File-update flows must always cold-cycle, even when SC is alive."""
    s = _make_strategy(kuiper=MagicMock(), ssh=MagicMock())
    s.update_boot_files = True
    s._sc_appears_alive = lambda: True  # would otherwise trigger warm path
    s.transition(Status.booting)
    s.power.off.assert_called_once()


# ---------- transition() integration --------------------------------------


def test_transition_unknown_raises():
    s = _make_strategy()
    with pytest.raises(StrategyError):
        s.transition(Status.unknown)


def test_transition_status_string_resolves():
    """Strings should map to enum values, mirroring BootFPGASoC."""
    s = _make_strategy()
    s.transition("powered_off")
    assert s.status == Status.powered_off


def test_transition_powered_off_calls_power_off():
    s = _make_strategy()
    s.transition(Status.powered_off)
    s.power.off.assert_called_once()


def test_transition_same_status_is_noop():
    s = _make_strategy()
    s.status = Status.powered_off
    s.transition(Status.powered_off)
    s.power.off.assert_not_called()


def test_transition_sd_mux_to_host_requires_sdmux_binding():
    s = _make_strategy()  # no sdmux
    # @never_retry wraps any inner exception in "is in broken state" and stores
    # the original on self.broken — check the original to verify the right error.
    with pytest.raises(StrategyError):
        s.transition(Status.sd_mux_to_host)
    assert isinstance(s.broken, StrategyError)
    assert "sdmux" in str(s.broken)


def test_transition_update_boot_files_noop_when_disabled():
    s = _make_strategy()
    s.update_boot_files = False
    s.transition(Status.update_boot_files)
    assert s.status == Status.update_boot_files
    # No SD-mux or SSH activity.
    s.target.activate.assert_not_called()


def test_transition_booted_full_happy_path():
    s = _make_strategy()
    s.warm_boot_if_sc_alive = False  # exercise the cold-cycle path explicitly
    s.sc_commands = ["uname -a"]
    # Versal banner expects two successful expects: kernel banner, then prompt.
    s.target_shell.console.expect.side_effect = [
        (None, b"Starting kernel ...\n", None, None),
        (None, b"some boot log\n", None, None),
    ]

    s.transition(Status.booted)

    assert s.status == Status.booted
    s.power.off.assert_called()
    s.power.on.assert_called()
    s.sc_shell.run_check.assert_called_once_with("uname -a", timeout=s.wait_for_sc_command_timeout)
    # Versal expected two console.expect calls (banner + prompt).
    assert s.target_shell.console.expect.call_count == 2
    # boot_log accumulated text from both phases.
    assert "Starting kernel" in s.boot_log
    assert "some boot log" in s.boot_log


def test_transition_shell_activates_target_shell():
    s = _make_strategy()
    s.target_shell.console.expect.side_effect = [
        (None, b"Starting kernel ...\n", None, None),
        (None, b"prompt\n", None, None),
    ]
    s.transition(Status.shell)
    assert s.status == Status.shell
    # target_shell activated again at shell state (after deactivate at end of booted).
    activate_targets = [c.args[0] for c in s.target.activate.call_args_list if c.args]
    assert activate_targets.count(s.target_shell) >= 2


# ---------- SC-reset-only mode (no power binding) ---------------------------

SC_RESET = ["sc_app -c setbootmode -t SD", "sc_app -c reset"]


def test_power_binding_is_optional():
    assert BootVPK180.bindings["power"] == {"PowerProtocol", None}


def test_no_power_booted_resets_via_sc_only():
    s = _make_strategy(power=None)
    s.warm_boot_if_sc_alive = False  # force the "cold" branch
    s.sc_commands = list(SC_RESET)
    s.target_shell.console.expect.side_effect = [
        (None, b"Starting kernel ...\n", None, None),
        (None, b"root@analog:~#\n", None, None),
    ]

    s.transition(Status.booted)

    assert s.status == Status.booted
    ran = [c.args[0] for c in s.sc_shell.run_check.call_args_list]
    assert ran == SC_RESET


def test_no_power_banner_retry_reruns_sc_reset():
    s = _make_strategy(power=None)
    s.sc_commands = list(SC_RESET)
    s.kernel_banner_retries = 1
    s.target_shell.console.expect.side_effect = [
        TimeoutError("no banner"),
        (None, b"Starting kernel ...\n", None, None),
    ]

    s._wait_for_versal_kernel()

    ran = [c.args[0] for c in s.sc_shell.run_check.call_args_list]
    assert ran == SC_RESET  # the retry restarted the Versal through the SC


def test_no_power_sc_login_retry_does_not_need_power():
    s = _make_strategy(power=None)
    s.sc_login_retries = 1
    calls = {"n": 0}

    def activate(driver):
        if driver is s.sc_shell:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("SC silent")

    s.target.activate.side_effect = activate
    s._wait_for_sc_alive()
    assert calls["n"] == 2


def test_no_power_warm_path():
    s = _make_strategy(power=None)
    s._sc_appears_alive = lambda: True
    s.transition(Status.booting)
    assert s.status == Status.booting


def test_no_power_powered_off_and_soft_off_do_not_raise(monkeypatch):
    monkeypatch.setattr("adi_lg_plugins.strategies.bootvpk180.time.sleep", lambda _s: None)
    s = _make_strategy(power=None)
    s.transition(Status.powered_off)
    assert s.status == Status.powered_off

    s.target_shell.console.expect.return_value = (None, b"", None, None)
    s.transition(Status.soft_off)
    assert s.status == Status.soft_off
    s.target_shell.console.sendline.assert_called_with("poweroff")


# ---------- power-off-only mode (power bound, power_cycle=False) ------------


def _power_off_only():
    s = _make_strategy()
    s.power_cycle = False
    s.sc_commands = list(SC_RESET)
    return s


def test_power_cycle_defaults_true():
    assert _make_strategy().power_cycle is True


def test_power_off_only_booting_turns_on_without_cycling():
    s = _power_off_only()
    s._sc_appears_alive = lambda: False  # board off / SC not up yet
    s.transition(Status.booting)
    s.power.on.assert_called_once()
    s.power.off.assert_not_called()


def test_power_off_only_retry_never_cycles():
    s = _power_off_only()
    s.kernel_banner_retries = 1
    s.target_shell.console.expect.side_effect = [
        TimeoutError("no banner"),
        (None, b"Starting kernel ...\n", None, None),
    ]
    s._wait_for_versal_kernel()
    s.power.off.assert_not_called()
    ran = [c.args[0] for c in s.sc_shell.run_check.call_args_list]
    assert ran == SC_RESET


def test_power_off_only_powered_off_from_shell_halts_then_cuts_power():
    s = _power_off_only()
    s.status = Status.shell
    order = []
    s.target_shell.console.sendline.side_effect = lambda cmd: order.append(("send", cmd))
    s.power.off.side_effect = lambda: order.append(("off",))
    s.transition(Status.powered_off)
    assert order == [("send", "poweroff"), ("off",)]
    s.target_shell.console.expect.assert_called_with("reboot: Power down", timeout=s.halt_timeout)


def test_power_off_only_powered_off_from_unknown_skips_halt():
    s = _power_off_only()
    s.transition(Status.powered_off)
    s.target_shell.console.sendline.assert_not_called()
    s.power.off.assert_called_once()


def test_power_off_only_halt_failure_still_cuts_power():
    s = _power_off_only()
    s.status = Status.shell
    s.target_shell.console.expect.side_effect = TimeoutError("no power-down line")
    s.transition(Status.powered_off)
    s.power.off.assert_called_once()


def test_power_cycle_true_powered_off_does_not_halt():
    s = _make_strategy()
    s.status = Status.shell
    s.transition(Status.powered_off)
    s.target_shell.console.sendline.assert_not_called()
    s.power.off.assert_called_once()


# ---------- passive SC boot watch (SC U-Boot autoboot) -----------------------


def _script_sc_console(s, results):
    """Make sc_shell.console.expect return/raise each item of *results* in turn."""
    from pexpect import TIMEOUT

    def expect(patterns, timeout):
        item = results.pop(0)
        if item == "timeout":
            raise TIMEOUT("quiet")
        return (item, b"", None, b"")

    s.sc_shell.console.expect.side_effect = expect


def test_sc_boot_watch_sends_nothing_before_quiet_timeout():
    s = _make_strategy()
    _script_sc_console(s, [0])
    s._await_sc_boot()
    s.sc_shell.console.sendline.assert_not_called()
    s.target.activate.assert_called_once_with(s.sc_shell.console)
    timeout = s.sc_shell.console.expect.call_args.kwargs["timeout"]
    assert timeout == s.sc_boot_quiet


def test_sc_boot_watch_pokes_only_after_silence():
    s = _make_strategy()
    _script_sc_console(s, ["timeout", 0])
    s._await_sc_boot()
    s.sc_shell.console.sendline.assert_called_once_with("")


def test_sc_boot_watch_answers_uboot_prompt_with_boot():
    s = _make_strategy()
    _script_sc_console(s, [2, 0])
    s._await_sc_boot()
    s.sc_shell.console.sendline.assert_called_once_with("boot")
    patterns = s.sc_shell.console.expect.call_args.args[0]
    assert patterns[2] == "ZynqMP> "


def test_sc_boot_watch_caps_boot_attempts():
    s = _make_strategy()
    s.sc_uboot_boot_retries = 2
    _script_sc_console(s, [2, 2, 2, 0])
    s._await_sc_boot()  # gives up without raising
    assert [c.args[0] for c in s.sc_shell.console.sendline.call_args_list] == ["boot", "boot"]


def test_sc_boot_watch_gives_up_at_deadline_without_raising():
    s = _make_strategy()
    s.sc_boot_timeout = 0
    s._await_sc_boot()
    s.sc_shell.console.expect.assert_not_called()


def test_sc_alive_runs_boot_watch_when_sc_not_known_alive():
    s = _make_strategy()
    _script_sc_console(s, [2, 0])
    s._wait_for_sc_alive()
    s.sc_shell.console.sendline.assert_called_once_with("boot")
    s.target.activate.assert_called_with(s.sc_shell)


def test_warm_path_skips_sc_boot_watch():
    s = _make_strategy()
    s.update_boot_files = False
    s._sc_appears_alive = MagicMock(return_value=True)
    s.transition(Status.booting)
    s.sc_shell.console.expect.reset_mock()
    s.target.activate.reset_mock()
    s._wait_for_sc_alive()
    s.sc_shell.console.expect.assert_not_called()
    s.target.activate.assert_called_once_with(s.sc_shell)


def test_cold_cycle_rearms_sc_boot_watch():
    s = _make_strategy()
    s._sc_known_alive = True
    s.power_cycle = False
    s._cold_cycle()
    assert s._sc_known_alive is False


def test_cold_power_on_sc_boot_recovers_from_uboot():
    """Run-B regression: board off, outlet on, SC autoboot stopped at U-Boot."""
    s = _make_strategy()
    s.power_cycle = False
    s.update_boot_files = False
    s._sc_appears_alive = MagicMock(return_value=False)
    _script_sc_console(s, ["timeout", 2, 0])
    s.transition(Status.booting)
    s._wait_for_sc_alive()
    s.power.on.assert_called()
    s.power.off.assert_not_called()
    assert [c.args[0] for c in s.sc_shell.console.sendline.call_args_list] == ["", "boot"]


# ---------- booting a given devicetree from U-Boot ------------------------


def _uboot_strategy(tmp_path, header):
    dtb = tmp_path / "tree.dtb"
    dtb.write_bytes(b"\xd0\x0d\xfe\xed" + b"\0" * 196)
    s = _make_strategy()
    s.devicetree = dtb
    shell = s.target_shell
    shell.prompt = "root@.*# "
    shell.console.expect.return_value = (0, b"## Total Size = 0xc8 = 200 Bytes", None, b"")
    shell.run_uboot.side_effect = lambda cmd, timeout=None: (
        [header] if cmd.startswith("fdt") else ["200 bytes read"],
        [],
        0,
    )
    return s, shell


def test_devicetree_boot_loads_kernel_then_dtb_over_xmodem(tmp_path, monkeypatch):
    s, shell = _uboot_strategy(tmp_path, "totalsize:\t\t0xc8 (200)")
    sent = []

    class Modem:
        def __init__(self, getc, putc):
            pass

        def send(self, stream):
            sent.append(stream.read())
            return True

    monkeypatch.setattr("adi_lg_plugins.strategies.bootvpk180.xmodem.XMODEM", Modem)
    s._boot_devicetree_from_uboot()

    assert sent == [(tmp_path / "tree.dtb").read_bytes()]
    shell.console.write.assert_called_with(b" ")
    lines = [c.args[0] for c in shell.console.sendline.call_args_list]
    assert lines == ["loadx 0x00001000", "booti 0x00200000 - 0x00001000"]
    assert shell.run_uboot.call_args_list[0].args[0] == "fatload mmc 0 0x00200000 Image"
    assert shell.prompt == "root@.*# "


def test_devicetree_boot_sets_bootargs_when_given(tmp_path, monkeypatch):
    s, shell = _uboot_strategy(tmp_path, "totalsize:\t\t0xc8 (200)")
    s.bootargs = "console=ttyAMA0 root=/dev/mmcblk0p2 rw rootwait"

    class Modem:
        def __init__(self, getc, putc):
            pass

        def send(self, stream):
            return True

    monkeypatch.setattr("adi_lg_plugins.strategies.bootvpk180.xmodem.XMODEM", Modem)
    s._boot_devicetree_from_uboot()
    cmds = [c.args[0] for c in shell.run_uboot.call_args_list]
    assert cmds[-1] == "setenv bootargs 'console=ttyAMA0 root=/dev/mmcblk0p2 rw rootwait'"


def test_devicetree_boot_refuses_a_short_transfer(tmp_path, monkeypatch):
    s, shell = _uboot_strategy(tmp_path, "totalsize:\t\t0x80 (128)")

    class Modem:
        def __init__(self, getc, putc):
            pass

        def send(self, stream):
            return True

    monkeypatch.setattr("adi_lg_plugins.strategies.bootvpk180.xmodem.XMODEM", Modem)
    with pytest.raises(StrategyError, match="does not match"):
        s._boot_devicetree_from_uboot()
    assert "booti 0x00200000 - 0x00001000" not in [
        c.args[0] for c in shell.console.sendline.call_args_list
    ]


def test_restart_reruns_the_sc_phase_without_power(tmp_path):
    s = _make_strategy()
    s.status = Status.shell
    calls = []
    s._wait_for_sc_alive = lambda: calls.append("sc_alive")
    s._run_sc_commands = lambda: calls.append("sc_commands")
    s._wait_for_versal_kernel = lambda: calls.append("kernel")
    s.target_shell.console.expect.return_value = (0, b"", None, b"")

    s.restart(devicetree=tmp_path / "tree.dtb", bootargs="root=/dev/mmcblk0p2")

    assert calls == ["sc_alive", "sc_commands", "kernel"]
    assert s.devicetree == tmp_path / "tree.dtb"
    assert s.bootargs == "root=/dev/mmcblk0p2"
    assert s.status == Status.shell
    s.power.off.assert_not_called()
    s.power.on.assert_not_called()
