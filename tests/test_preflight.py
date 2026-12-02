from pathlib import Path
from subprocess import CompletedProcess

import pytest
from click.testing import CliRunner

from adi_lg_plugins.tools import preflight
from adi_lg_plugins.tools.cli import cli


def test_doctor_reports_active_interpreter_client(monkeypatch):
    monkeypatch.setattr(preflight, "_package_version", lambda name: "1.2.3")
    monkeypatch.setattr(preflight, "find_labgrid_client", lambda: Path("/usr/bin/labgrid-client"))
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda *args, **kwargs: CompletedProcess(args[0], 0, "", ""),
    )

    checks = preflight.collect_doctor_checks()

    assert next(c for c in checks if c.name == "python").status == "PASS"
    assert next(c for c in checks if c.name == "labgrid").status == "PASS"
    assert next(c for c in checks if c.name == "adi-labgrid-plugins").status == "PASS"
    assert next(c for c in checks if c.name == "labgrid-client").status == "WARN"


def test_doctor_reports_fresh_plugin_import_failure(monkeypatch):
    monkeypatch.setattr(preflight, "_package_version", lambda name: "1.2.3")
    monkeypatch.setattr(preflight, "find_labgrid_client", lambda: Path("/usr/bin/labgrid-client"))
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda *args, **kwargs: CompletedProcess(args[0], 1, "", "ImportError: broken plugin"),
    )

    checks = preflight.collect_doctor_checks()

    plugin_import = next(c for c in checks if c.name == "plugin-import")
    assert plugin_import.status == "FAIL"
    assert "broken plugin" in plugin_import.detail


def test_doctor_json_is_machine_readable(monkeypatch):
    monkeypatch.setattr(
        preflight,
        "collect_doctor_checks",
        lambda: [preflight.Check("plugin-import", "PASS", "registered")],
    )

    result = CliRunner().invoke(cli, ["doctor", "--json"])

    assert result.exit_code == 0
    assert '"name": "plugin-import"' in result.output
    assert '"status": "PASS"' in result.output


def test_validate_environment_requires_plugin_import(tmp_path):
    config = tmp_path / "environment.yaml"
    config.write_text("targets:\n  main: {}\n", encoding="utf-8")

    checks = preflight.validate_environment(config, "main")

    assert next(c for c in checks if c.name == "imports").status == "FAIL"
    assert "adi_lg_plugins" in next(c for c in checks if c.name == "imports").detail


def test_validate_env_cli_accepts_plugin_config_without_importing_config(tmp_path):
    config = tmp_path / "environment.yaml"
    config.write_text("imports: [adi_lg_plugins]\ntargets:\n  main: {}\n", encoding="utf-8")

    result = CliRunner().invoke(cli, ["validate-env", str(config), "--target", "main", "--json"])

    assert result.exit_code == 0
    assert '"name": "target-shape"' in result.output
    assert '"status": "PASS"' in result.output


def test_validate_env_reports_missing_target(tmp_path):
    config = tmp_path / "environment.yaml"
    config.write_text("imports: [adi_lg_plugins]\ntargets:\n  main: {}\n", encoding="utf-8")

    result = CliRunner().invoke(cli, ["validate-env", str(config), "--target", "other"])

    assert result.exit_code != 0
    assert "not in targets: main" in result.output


def test_read_only_client_rejects_mutating_command_before_subprocess(monkeypatch):
    invoked = False

    def called(*args, **kwargs):
        nonlocal invoked
        invoked = True
        return CompletedProcess(args[0], 0)

    monkeypatch.setattr(preflight.subprocess, "run", called)
    result = CliRunner().invoke(cli, ["client", "-x", "coordinator:20408", "-p", "nuc", "acquire"])

    assert result.exit_code != 0
    assert "only read-only" in result.output
    assert not invoked


def test_read_only_client_rejects_state_option_before_subprocess(monkeypatch):
    monkeypatch.setattr(
        preflight.subprocess, "run", lambda *args, **kwargs: pytest.fail("must not run")
    )

    result = CliRunner().invoke(cli, ["client", "--state", "shell", "places"])

    assert result.exit_code != 0
    assert "only read-only" in result.output
