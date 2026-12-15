"""Exercise the bootstrap and Click setup without touching host services."""

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from adi_lg_plugins.tools import exporter_setup as setup
from adi_lg_plugins.tools.cli import cli

INSTALLER = Path(__file__).resolve().parents[1] / "scripts/install-exporter.sh"


@pytest.mark.skipif(shutil.which("script") is None, reason="requires util-linux script")
def test_piped_bootstrap_hands_terminal_to_adi_lg(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bootstrap = tmp_path / "bootstrap.sh"
    bootstrap.write_text(
        INSTALLER.read_text().replace("-d /run/systemd/system && $EUID != 0", "-d /")
    )
    mocks = {
        "curl": 'printf "%s" "$1 $2" > "$4"',
        "sudo": "exit 1",
        "dpkg-query": 'printf "install ok installed\\ninstall ok installed\\n"',
        "python3": """if [[ $* == '-m venv '* ]]; then
    mkdir -p "$3/bin"
    cat > "$3/bin/python" <<'PYTHON'
#!/bin/bash
printf '%s\\n' "$*" >> "$HOME/installs"
PYTHON
    cat > "$3/bin/adi-lg" <<'CLI'
#!/bin/bash
[[ -t 0 ]] || exit 1
read -r answer
printf 'adi-lg %s answered %s\\n' "$*" "$answer"
CLI
    chmod +x "$3/bin/"*
fi""",
    }
    for name, body in mocks.items():
        command = bin_dir / name
        command.write_text(f"#!/bin/bash\n{body}\n")
        command.chmod(0o700)
    for _ in range(2):
        result = subprocess.run(
            [
                "script",
                "-qec",
                f"cat {shlex.quote(str(bootstrap))} | bash -s -- https://lab.example/",
                "/dev/null",
            ],
            input="hello\n",
            text=True,
            capture_output=True,
            timeout=15,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "HOME": str(tmp_path),
                "TMPDIR": str(tmp_path),
            },
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (
            "adi-lg setup-exporter --dashboard https://lab.example answered hello" in result.stdout
        )
    [install] = (tmp_path / "installs").read_text().splitlines()
    assert install.startswith("-m pip install labgrid==26.0.1 ")
    assert not list(tmp_path.glob("tmp.*"))


@pytest.fixture
def host(tmp_path, monkeypatch):
    commands = []
    units = []
    events = []
    resource_reads = []
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("labgrid-client", "labgrid-exporter"):
        program = bin_dir / name
        program.touch(mode=0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(setup.sys, "executable", str(bin_dir / "python"))
    monkeypatch.setattr(setup.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(setup.platform, "system", lambda: "Linux")
    monkeypatch.setattr(setup.os, "geteuid", lambda: 1000)
    monkeypatch.setattr("pwd.getpwuid", lambda uid: SimpleNamespace(pw_name="bench-user"))
    monkeypatch.setattr(setup.socket, "gethostname", lambda: "bench")
    monkeypatch.setattr(setup.socket, "getfqdn", lambda: "bench.example")
    monkeypatch.setattr(setup.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(setup.sysconfig, "get_path", lambda name: str(tmp_path))
    monkeypatch.setattr(setup.time, "sleep", lambda seconds: None)
    is_dir = Path.is_dir
    monkeypatch.setattr(
        Path, "is_dir", lambda path: path == Path("/run/systemd/system") or is_dir(path)
    )

    def run(args, **kwargs):
        commands.append(args)
        if args[:2] == ["systemctl", "cat"]:
            return SimpleNamespace(returncode=1)
        if args[:2] == ("sudo", "bash"):
            units.append(kwargs["input"])
        if Path(args[0]).name == "labgrid-client":
            if "-vv" in args:
                return SimpleNamespace(stdout="")
            resource_reads.append(args)
            if len(resource_reads) == 1:
                raise subprocess.TimeoutExpired(args, 10)
            return SimpleNamespace(stdout="bench/dut/NetworkSerialPort")
        return SimpleNamespace(returncode=0)

    def post(url, **kwargs):
        assert url == "https://lab.example/api/deployments/events"
        assert kwargs["headers"] == {"Authorization": "Bearer token"}
        assert kwargs["allow_redirects"] is False
        events.append(kwargs["json"]["status"])
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr(setup.subprocess, "run", run)
    monkeypatch.setattr(setup.requests, "post", post)
    return SimpleNamespace(commands=commands, units=units, events=events)


def test_cli_installs_generated_serial_yaml_and_reports_progress(tmp_path, monkeypatch, host):
    monkeypatch.setattr(setup.Path, "is_char_device", lambda path: path == Path("/dev/tty"))
    real_access = os.access
    monkeypatch.setattr(
        setup.os, "access", lambda path, mode: path == Path("/dev/tty") or real_access(path, mode)
    )
    monkeypatch.setattr(setup, "_serial_path", lambda dashboard: "/usr/bin")
    result = CliRunner().invoke(
        cli,
        ["setup-exporter", "--dashboard", "https://lab.example"],
        input="\n\n\n\n/dev/tty\nDUT\n\ntoken\ny\n",
    )
    assert result.exit_code == 0, (result.output, result.exception)
    config = tmp_path / ".local/share/labgrid-exporter/bench/resources.yaml"
    assert yaml.safe_load(config.read_text()) == {
        "DUT": {"console": {"cls": "RawSerialPort", "port": "/dev/tty", "speed": 115200}}
    }
    assert "bench/DUT/*" in result.output
    assert "token" not in result.output.replace("Deployment token", "")
    assert (
        "sudo",
        "systemctl",
        "enable",
        "--now",
        "labgrid-exporter-bench.service",
    ) in host.commands
    [unit] = host.units
    assert "User=bench-user" in unit
    assert f"-c lab.example:20408 -n bench --hostname=bench.example {config}" in unit
    assert host.events == [
        "installer_started",
        "packages_installed",
        "setup_started",
        "exporter_ready",
    ]


def test_cli_validates_existing_template_and_preserves_its_path(tmp_path, host):
    config = tmp_path / "resources.yaml"
    original = "{% include 'dut.yaml' %}"
    config.write_text(original)
    (tmp_path / "dut.yaml").write_text("{{ name }}: {thing: {cls: NetworkService}}\n")
    result = CliRunner().invoke(
        setup.setup_exporter_cmd, input=f"lab.example:20408\n\n\n{config}\nn\ny\n"
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert config.read_text() == original
    assert f"--hostname=bench.example {config}" in host.units[0]
    assert not host.events


def test_cli_rejects_bad_yaml_before_install(tmp_path, host):
    config = tmp_path / "resources.yaml"
    config.write_text("DUT: [invalid")
    result = CliRunner().invoke(
        setup.setup_exporter_cmd, input=f"lab.example:20408\n\n\n{config}\n"
    )
    assert result.exit_code == 1
    assert "Cannot load exporter YAML" in result.output
    assert not host.units


def test_cli_reports_systemd_failure(tmp_path, monkeypatch, host):
    config = tmp_path / "resources.yaml"
    config.write_text("DUT: {thing: {cls: NetworkService}}")
    run = setup.subprocess.run

    def fail_enable(args, **kwargs):
        if args[:3] == ("sudo", "systemctl", "enable"):
            raise subprocess.CalledProcessError(1, args)
        return run(args, **kwargs)

    monkeypatch.setattr(setup.subprocess, "run", fail_enable)
    result = CliRunner().invoke(
        setup.setup_exporter_cmd,
        ["--dashboard", "https://lab.example"],
        input=f"\n\n\n{config}\nn\ntoken\ny\n",
    )
    assert result.exit_code == 1
    assert host.events == ["installer_started", "packages_installed", "setup_started", "failed"]
    assert "sudo failed" in result.output


@pytest.mark.parametrize("version, supported", [("4.6.0", False), ("4.6.1", True), ("5.0.0", True)])
def test_ser2net_version(tmp_path, version, supported):
    program = tmp_path / "ser2net"
    program.write_text(f"#!/bin/sh\nprintf 'ser2net version {version}\\n'\n")
    program.chmod(0o700)
    assert setup._supports_serial(program) is supported
