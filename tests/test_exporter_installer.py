"""Exercise the installer without installing packages or touching systemd."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[1] / "scripts/install-exporter.sh"


def test_generated_serial_yaml_and_ser2net_version(tmp_path):
    yaml_path = tmp_path / "resources.yaml"
    ser2net = tmp_path / "ser2net"
    ser2net.write_text("#!/bin/sh\nprintf 'ser2net version %s\\n' \"$TEST_VERSION\"\n")
    ser2net.chmod(0o700)
    subprocess.run(
        [
            "bash",
            "-c",
            """
source "$1"
write_serial_config "$2" BOARD /dev/ttyUSB0 115200
TEST_VERSION=4.6.1 ser2net_supported "$3"
! TEST_VERSION=4.6.0 ser2net_supported "$3"
TEST_VERSION=5.0.0 ser2net_supported "$3"
""",
            "test",
            str(INSTALLER),
            str(yaml_path),
            str(ser2net),
        ],
        check=True,
    )
    assert yaml_path.read_text() == (
        'BOARD:\n  console:\n    cls: RawSerialPort\n    port: "/dev/ttyUSB0"\n    speed: 115200\n'
    )


@pytest.mark.skipif(shutil.which("script") is None, reason="requires util-linux script")
def test_piped_installer_runs_complete_service_flow(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    config = tmp_path / "resources.yaml"
    config.write_text("DUT: {}\n")
    commands = tmp_path / "commands"
    unit = tmp_path / "unit"

    # Replace the environment checks and the package and service commands. No
    # host service, dependency, coordinator, or credentials are used by this test.
    setup = tmp_path / "setup.sh"
    setup.write_text(INSTALLER.read_text().replace("-d /run/systemd/system", "-d /"))
    mocks = {
        "id": 'printf "lab-user\\n"',
        "hostname": 'printf "bench\\n"',
        "sudo": (
            'printf "%s\\n" "$*" >> "$MOCK_COMMANDS"\n'
            'if [[ $1 == bash ]]; then cat > "$MOCK_UNIT"; fi'
        ),
        "systemctl": "[[ $1 == is-active ]]",
        "python3": """if [[ $1 == -m && $2 == venv ]]; then
    mkdir -p "$3/bin" "$3/site-packages"
    export MOCK_SITE="$3/site-packages"
    cat > "$3/bin/python" <<PYTHON
#!/bin/bash
[[ \\$* == *getsitepackages* ]] && printf '%s\\n' "$MOCK_SITE"
exit 0
PYTHON
    cat > "$3/bin/labgrid-client" <<'CLIENT'
#!/bin/bash
if [[ $* != *--exporter* ]]; then printf 'bench/DUT/NetworkSerialPort\\n'; fi
CLIENT
    chmod +x "$3/bin/"*
else
    exec "$REAL_PYTHON" "$@"
fi""",
    }
    for name, body in mocks.items():
        command = bin_dir / name
        command.write_text(f"#!/bin/bash\n{body}\n")
        command.chmod(0o700)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "MOCK_COMMANDS": str(commands),
        "MOCK_UNIT": str(unit),
        "REAL_PYTHON": sys.executable,
    }
    if os.geteuid() == 0:
        pytest.skip("the installer deliberately rejects root")
    result = subprocess.run(
        [
            "script",
            "-qec",
            f"cat {shlex.quote(str(setup))} | bash -s -- https://lab.example",
            "/dev/null",
        ],
        input=f"\n\n\n{config}\nn\n\ny\n",
        text=True,
        capture_output=True,
        timeout=15,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Exporter bench is running" in result.stdout
    assert "enable --now labgrid-exporter-bench.service" in commands.read_text()
    assert "User=lab-user" in unit.read_text()
    assert f"--hostname=bench {config}" in unit.read_text()
