"""Unit tests for BootSelMap's kernel console and dmesg diagnostics."""

import logging
from unittest import mock

import pytest
from labgrid.strategy import StrategyError

from adi_lg_plugins.strategies.bootselmap import BootSelMap, Status, _parse_console_loglevel


def _strategy(tmp_path=None, console_loglevel=None):
    s = BootSelMap.__new__(BootSelMap)
    s.status = Status.trigger_selmap_boot
    s.target = mock.MagicMock()
    s.logger = logging.getLogger("test_bootselmap")
    s.ssh = mock.MagicMock()
    s.ssh.run.return_value = (["line one", "line two"], [], 0)
    s.shell = mock.MagicMock()
    s.console_loglevel = console_loglevel
    s.dmesg_log_dir = str(tmp_path) if tmp_path else None
    s._dmesg_capture_count = 0
    return s


@pytest.mark.parametrize("value,expected", [(None, None), ("", None), ("7", 7), (0, 0), (8, 8)])
def test_parse_console_loglevel(value, expected):
    assert _parse_console_loglevel(value) == expected


@pytest.mark.parametrize("value", ["9", "-1", "info"])
def test_parse_console_loglevel_rejects_bad_values(value):
    with pytest.raises(StrategyError):
        _parse_console_loglevel(value)


def test_enable_kernel_console_disabled_by_default():
    s = _strategy()
    s._enable_kernel_console()
    s.ssh.run.assert_not_called()


def test_enable_kernel_console_quits_plymouth_and_sets_level():
    s = _strategy(console_loglevel=7)
    s._enable_kernel_console()
    commands = [c.args[0] for c in s.ssh.run.call_args_list]
    assert any(
        "plymouth quit" in c and "dmesg --console-on" in c and "dmesg --console-level 7" in c
        for c in commands
    )


def test_save_dmesg_writes_numbered_files(tmp_path):
    s = _strategy(tmp_path)
    first = s._save_dmesg("after_selmap")
    second = s._save_dmesg("booted_virtex")
    assert first.endswith("01_after_selmap.dmesg.txt")
    assert second.endswith("02_booted_virtex.dmesg.txt")
    assert (tmp_path / "01_after_selmap.dmesg.txt").read_text() == "line one\nline two\n"
    s.ssh.run.assert_called_with("dmesg --decode", timeout=30)


def test_save_dmesg_skipped_without_dir():
    s = _strategy()
    assert s._save_dmesg("after_selmap") is None
    s.ssh.run.assert_not_called()


def test_save_dmesg_swallows_ssh_failure(tmp_path):
    s = _strategy(tmp_path)
    s.ssh.run.side_effect = TimeoutError("DUT hung")
    assert s._save_dmesg("virtex_boot_failed") is None
    assert list(tmp_path.iterdir()) == []
    s.target.deactivate.assert_called_with(s.ssh)


def _undecorated_transition():
    fn = BootSelMap.__dict__["transition"]
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def test_wait_for_virtex_boot_failure_saves_dmesg_and_reraises(tmp_path):
    s = _strategy(tmp_path)
    s.status = Status.trigger_selmap_boot
    s.transition = mock.MagicMock()  # stub the recursive trigger_selmap_boot step
    with (
        mock.patch.object(s, "_wait_for_virtex_boot", side_effect=TimeoutError("serial")),
        pytest.raises(TimeoutError),
    ):
        _undecorated_transition()(s, Status.wait_for_virtex_boot, step=mock.MagicMock())
    assert (tmp_path / "01_virtex_boot_failed.dmesg.txt").exists()
    assert s.status == Status.trigger_selmap_boot


def test_wait_for_virtex_boot_success_saves_dmesg(tmp_path):
    s = _strategy(tmp_path)
    s.transition = mock.MagicMock()
    with mock.patch.object(s, "_wait_for_virtex_boot"):
        _undecorated_transition()(s, Status.wait_for_virtex_boot, step=mock.MagicMock())
    assert (tmp_path / "01_booted_virtex.dmesg.txt").exists()
    assert s.status == Status.wait_for_virtex_boot


class _StopPolling(BaseException):
    """Escapes the poll loop; BaseException so no handler in the strategy catches it."""


NOT_FOUND = "iio_attr: Error : could not find device (axi-ad9084-rx-hpc)"


def _polling_strategy(console_loglevel=None):
    s = _strategy(console_loglevel=console_loglevel)
    s.iio_jesd_driver_name = "axi-ad9084-rx-hpc"
    return s


def test_wait_for_virtex_boot_polls_serial_shell_by_default():
    s = _polling_strategy()
    s.shell.run.side_effect = [([NOT_FOUND], [], 1), _StopPolling]
    with (
        mock.patch("adi_lg_plugins.strategies.bootselmap.time.sleep"),
        pytest.raises(_StopPolling),
    ):
        s._wait_for_virtex_boot()
    assert s.shell.run.call_count == 2
    assert s.shell.run.call_args.kwargs == {"timeout": 4}
    s.ssh.run.assert_not_called()


def test_wait_for_virtex_boot_serial_timeout_is_fatal():
    s = _polling_strategy()
    s.shell.run.side_effect = TimeoutError("serial")
    with pytest.raises(TimeoutError):
        s._wait_for_virtex_boot()
    assert s.shell.run.call_count == 1


def test_wait_for_virtex_boot_polls_over_ssh_when_console_level_is_raised():
    s = _polling_strategy(console_loglevel=7)
    # Over SSH "could not find device" arrives on stderr.
    s.ssh.run.side_effect = [
        ([], [NOT_FOUND], 1),
        TimeoutError("iio_attr blocked during probe"),
        ([], [], 255),
        _StopPolling,
    ]
    with (
        mock.patch("adi_lg_plugins.strategies.bootselmap.time.sleep"),
        pytest.raises(_StopPolling),
    ):
        s._wait_for_virtex_boot()
    assert s.ssh.run.call_count == 4
    s.shell.run.assert_not_called()


def test_wait_for_virtex_boot_gives_up_after_consecutive_ssh_failures():
    s = _polling_strategy(console_loglevel=7)
    s.ssh.run.side_effect = TimeoutError("DUT hung")
    with mock.patch("adi_lg_plugins.strategies.bootselmap.time.sleep"), pytest.raises(TimeoutError):
        s._wait_for_virtex_boot()
    assert s.ssh.run.call_count == 10


def test_console_level_is_saved_and_restored():
    s = _strategy(console_loglevel=7)
    s.ssh.run.return_value = (["3\t4\t1\t3"], [], 0)
    s._enable_kernel_console()
    s.ssh.run.reset_mock()
    s._restore_kernel_console()
    s.ssh.run.assert_called_once_with("dmesg --console-level 3", timeout=30)
    # A second restore has nothing left to do.
    s._restore_kernel_console()
    s.ssh.run.assert_called_once()


def test_restore_console_level_noop_when_not_raised():
    s = _strategy()
    s._restore_kernel_console()
    s.ssh.run.assert_not_called()


def test_wait_for_virtex_boot_success_restores_console_level(tmp_path):
    s = _strategy(tmp_path, console_loglevel=7)
    s._saved_console_level = 3
    s.transition = mock.MagicMock()
    with mock.patch.object(s, "_wait_for_virtex_boot"):
        _undecorated_transition()(s, Status.wait_for_virtex_boot, step=mock.MagicMock())
    commands = [c.args[0] for c in s.ssh.run.call_args_list]
    assert commands == ["dmesg --console-level 3", "dmesg --decode"]


def test_ssh_polling_drains_the_serial_console():
    s = _polling_strategy(console_loglevel=7)
    s.shell.console.read.side_effect = [b"[ 55.5] ad9088 spi6.0: ...\r\n", TimeoutError("empty")]
    s.ssh.run.side_effect = [([], [NOT_FOUND], 1), _StopPolling]
    with (
        mock.patch("adi_lg_plugins.strategies.bootselmap.time.sleep"),
        pytest.raises(_StopPolling),
    ):
        s._wait_for_virtex_boot()
    assert s.shell.console.read.call_count >= 2
    assert s.shell.console.read.call_args.kwargs == {"size": 1, "max_size": 65536, "timeout": 0.0}


def test_drain_serial_stops_after_max_reads():
    s = _strategy()
    s.shell.console.read.return_value = b"x"
    s._drain_serial(max_reads=5)
    assert s.shell.console.read.call_count == 5


def test_serial_polling_does_not_drain():
    s = _polling_strategy()
    s.shell.run.side_effect = [([NOT_FOUND], [], 1), _StopPolling]
    with (
        mock.patch("adi_lg_plugins.strategies.bootselmap.time.sleep"),
        pytest.raises(_StopPolling),
    ):
        s._wait_for_virtex_boot()
    s.shell.console.read.assert_not_called()
