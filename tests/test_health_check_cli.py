"""Unit tests for the adi-lg health-check CLI command."""

from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from adi_lg_plugins.hw_ci.schema import Place
from adi_lg_plugins.tools import health_check_cli
from adi_lg_plugins.tools.cli import cli
from adi_lg_plugins.tools.health_check_cli import (
    EXIT_BUSY,
    EXIT_NOT_FOUND,
    EXIT_SUCCESS,
    HealthCheckResult,
)


@pytest.fixture
def runner():
    return CliRunner()


def test_health_check_help(runner):
    result = runner.invoke(cli, ["health-check", "--help"])
    assert result.exit_code == 0
    assert "Run an automated boot health check on a deployed board" in result.output


@patch("adi_lg_plugins.tools.health_check_cli.run_health_check")
def test_health_check_passed(mock_run, runner):
    mock_run.return_value = HealthCheckResult(
        place="mini2",
        status="passed",
        boot_strategy="BootFPGASoC",
        image="2023_R2_P1",
        ip_address="192.168.1.102",
        iiod_reachable=True,
        duration=25.4,
        uname="Linux analog 5.15.0 #1 SMP",
    )

    result = runner.invoke(cli, ["health-check", "-p", "mini2"])
    assert result.exit_code == EXIT_SUCCESS
    assert "Health check passed for 'mini2'" in result.output
    assert "192.168.1.102" in result.output
    assert "Linux analog" in result.output


@patch("adi_lg_plugins.tools.health_check_cli.run_health_check")
def test_health_check_json_output(mock_run, runner):
    mock_run.return_value = HealthCheckResult(
        place="mini2",
        status="passed",
        boot_strategy="BootFPGASoC",
        image="2023_R2_P1",
        ip_address="192.168.1.102",
        iiod_reachable=True,
        duration=25.4,
        drivers=["cf-ad9361-lpc", "ad9361-phy"],
    )

    result = runner.invoke(cli, ["health-check", "-p", "mini2", "--json", "-d"])
    assert result.exit_code == EXIT_SUCCESS
    mock_run.assert_called_once_with(
        "mini2", coord=None, image=None, power_down=True, fetch_drivers=True, timeout=900.0
    )
    data = json.loads(result.output)
    assert data["place"] == "mini2"
    assert data["status"] == "passed"
    assert data["iiod_reachable"] is True
    assert data["drivers"] == ["cf-ad9361-lpc", "ad9361-phy"]


@patch("adi_lg_plugins.tools.health_check_cli.run_health_check")
def test_health_check_with_drivers_text(mock_run, runner):
    mock_run.return_value = HealthCheckResult(
        place="mini2",
        status="passed",
        boot_strategy="BootFPGASoC",
        image="2023_R2_P1",
        ip_address="192.168.1.102",
        iiod_reachable=True,
        duration=25.4,
        drivers=["cf-ad9361-lpc", "ad9361-phy"],
    )

    result = runner.invoke(cli, ["health-check", "-p", "mini2", "--drivers"])
    assert result.exit_code == EXIT_SUCCESS
    assert "Drivers Found (2):" in result.output
    assert "cf-ad9361-lpc" in result.output
    assert "ad9361-phy" in result.output


@patch("adi_lg_plugins.tools.health_check_cli.run_health_check")
def test_health_check_busy(mock_run, runner):
    mock_run.return_value = HealthCheckResult(
        place="mini2",
        status="busy",
        error_message="Place 'mini2' is currently acquired",
        duration=0.5,
    )

    result = runner.invoke(cli, ["health-check", "-p", "mini2"])
    assert result.exit_code == EXIT_BUSY
    assert "is busy" in result.output


@patch("adi_lg_plugins.tools.health_check_cli.run_health_check")
def test_health_check_not_found(mock_run, runner):
    mock_run.return_value = HealthCheckResult(
        place="nonexistent",
        status="error",
        error_message="Place 'nonexistent' not found",
        duration=0.2,
    )

    result = runner.invoke(cli, ["health-check", "-p", "nonexistent"])
    assert result.exit_code == EXIT_NOT_FOUND
    assert "Error: Place 'nonexistent' not found" in result.output


@pytest.mark.parametrize(
    ("model", "devices", "expected_error"),
    [
        ("Analog Devices AD9081-FMC-EBZ-VPK180 Rev.A", [], "booted Analog Devices AD9081"),
        (
            "Analog Devices AD9084-FMCA-EBZ @Xilinx/vpk180",
            ["axi-ad9084-rx-hpc"],
            "axi-ad9084-tx-hpc",
        ),
        (
            "Analog Devices AD9084-FMCA-EBZ @Xilinx/vpk180",
            ["axi-ad9084-rx-hpc", "axi-ad9084-tx-hpc"],
            None,
        ),
    ],
)
def test_preloaded_sd_verifies_the_booted_board(
    monkeypatch, capsys, model, devices, expected_error
):
    place = Place("vpk180", "vpk180", "ad9084", "BootVPK180")
    get_catalog = Mock(
        return_value={
            "boards": {
                "ad9084": {
                    "carriers": {
                        "vpk180": {
                            "health_check": {
                                "boot_source": "preloaded-sd",
                                "model_contains": "AD9084-FMCA-EBZ",
                                "iio_devices": ["axi-ad9084-rx-hpc", "axi-ad9084-tx-hpc"],
                            }
                        }
                    }
                }
            }
        }
    )
    monkeypatch.setattr(health_check_cli, "_get_json", get_catalog)
    monkeypatch.setattr(health_check_cli, "list_live_places", lambda _: ([place], []))
    monkeypatch.setattr(health_check_cli, "_is_place_acquired", lambda *_: False)
    monkeypatch.setattr(health_check_cli, "_acquire_place", Mock())
    release = Mock()
    monkeypatch.setattr(health_check_cli, "_release_place", release)
    monkeypatch.setattr(health_check_cli, "render_env_to", Mock())
    monkeypatch.setattr(health_check_cli, "resolve_uri", lambda *_, **__: "ip:192.0.2.9")
    verify_iio = Mock()
    monkeypatch.setattr(health_check_cli, "verify_iio_context", verify_iio)
    # Keep the coordinator env mutation isolated from other tests.
    monkeypatch.setenv("LG_COORDINATOR", "coordinator:20408")
    target = Mock()
    monkeypatch.setattr(
        "labgrid.Environment", Mock(return_value=Mock(get_target=Mock(return_value=target)))
    )

    def run_shell(cmd):
        if "device-tree/model" in cmd:
            return [model], [], 0
        if cmd == "uname -a":
            return ["Linux analog 6.12.77"], [], 0
        if "/sys/bus/iio" in cmd:
            return devices, [], 0
        pytest.fail(f"Unexpected DUT command: {cmd}")

    monkeypatch.setattr(health_check_cli, "get_dut_shell", lambda _: Mock(run=run_shell))
    result = health_check_cli.run_health_check("vpk180", image="2023_R2_P1")

    assert result.boot_source == "preloaded-sd"
    assert result.image is None
    assert result.boot_model == model
    assert result.uname == "Linux analog 6.12.77"
    assert "Booting existing SD image" in capsys.readouterr().err
    target.get_resource.assert_not_called()
    release.assert_called_once_with("coordinator:20408", "vpk180")
    assert [call.args for call in target.get_driver.return_value.transition.call_args_list] == [
        ("shell",),
        ("powered_off",),
    ]
    if expected_error:
        assert result.status == "failed"
        assert expected_error in result.error_message
        verify_iio.assert_not_called()
    else:
        assert result.status == "passed"
        assert result.drivers == devices
        verify_iio.assert_called_once()
