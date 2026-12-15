"""Interactive installation of a local labgrid exporter."""

from __future__ import annotations

import io
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import click
import requests
import yaml
from jinja2 import TemplateError
from labgrid.exceptions import NoConfigFoundError
from labgrid.remote.config import ResourceConfig

from .runner_setup.service import generate_exporter_service_unit

_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_NAME = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = r"[a-zA-Z0-9][a-zA-Z0-9.-]*"
_ADDRESS = rf"(?:{_HOST}|\[[a-fA-F0-9:]+\])"
_PATH = r"/[a-zA-Z0-9_./:+-]+"


class CheckedText(click.ParamType):
    name = "text"

    def __init__(self, pattern: str, hint: str):
        self.pattern = pattern
        self.hint = hint

    def convert(self, value, param, ctx):
        if not re.fullmatch(self.pattern, value):
            self.fail(self.hint, param, ctx)
        return value


@dataclass
class Progress:
    dashboard: str
    exporter: str
    token: str
    attempt: str

    def report(self, status: str, message: str) -> None:
        if not self.token:
            return
        try:
            response = requests.post(
                f"{self.dashboard}/api/deployments/events",
                headers={"Authorization": f"Bearer {self.token}"},
                json={
                    "hostname": self.exporter,
                    "event_id": f"exporter-{self.attempt}-{status}",
                    "status": status,
                    "message": message,
                },
                timeout=8,
                allow_redirects=False,
            )
            if not 200 <= response.status_code < 300:
                raise requests.RequestException()
        except requests.RequestException:
            click.echo("Dashboard reporting is unavailable. Continuing locally.", err=True)
            self.token = ""


def _run(*args: str, **kwargs) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, check=True, **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise click.ClickException(f"{args[0]} failed: {exc}") from exc


def _resources(client: Path, coordinator: str, exporter: str, *, all_resources=False) -> str:
    flags = ["-vv"] if all_resources else []
    return _run(
        str(client),
        "-x",
        coordinator,
        *flags,
        "resources",
        "--exporter",
        exporter,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()


def _serial_path(dashboard: str | None) -> str:
    prefix = Path.home() / ".local/share/labgrid-ser2net"
    local_program = prefix / "sbin/ser2net"
    system_program = shutil.which("ser2net")
    for candidate in (local_program, Path(system_program) if system_program else None):
        if candidate and _supports_serial(candidate):
            return f"{candidate.absolute().parent}:{_SYSTEM_PATH}"
    if not dashboard or not shutil.which("apt-get"):
        raise click.ClickException("Install ser2net 4.6.1 or newer for serial consoles.")
    click.confirm("Build ser2net in your home directory now?", default=True, abort=True)
    _run("sudo", "apt-get", "update")
    _run(
        "sudo",
        "apt-get",
        "install",
        "-y",
        "--no-install-recommends",
        "build-essential",
        "pkg-config",
        "libyaml-dev",
        "libssl-dev",
    )
    prefix.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        script = Path(directory) / "install-ser2net.sh"
        _run("curl", "-fsS", f"{dashboard}/api/deployments/install-ser2net.sh", "-o", str(script))
        _run(
            "bash", str(script), str(prefix), env={**os.environ, "LABGRID_KEEP_SYSTEM_SER2NET": "1"}
        )
    if not _supports_serial(local_program):
        raise click.ClickException("The ser2net build did not install a compatible executable.")
    return f"{local_program.parent}:{_SYSTEM_PATH}"


def _supports_serial(program: Path) -> bool:
    if not program.is_file():
        return False
    try:
        result = _run(str(program), "-v", capture_output=True, text=True, timeout=5)
    except click.ClickException:
        return False
    version = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout + result.stderr)
    return bool(version and tuple(map(int, version.groups())) >= (4, 6, 1))


def _validate_config(config: Path, name: str, hostname: str) -> None:
    # ResourceConfig prints the rendered YAML, which can contain credentials.
    try:
        with redirect_stdout(io.StringIO()):
            resources = ResourceConfig(
                str(config),
                {"env": os.environ, "isolated": False, "hostname": hostname, "name": name},
            ).data
    except (OSError, ValueError, NoConfigFoundError, TemplateError, yaml.YAMLError) as exc:
        raise click.ClickException(
            f"Cannot load exporter YAML {config} ({type(exc).__name__}). Check its syntax and includes."
        ) from exc
    if not isinstance(resources, dict) or any(
        not isinstance(group, dict)
        or any(
            entry != "location" and params is not None and not isinstance(params, dict)
            for entry, params in group.items()
        )
        for group in resources.values()
    ):
        raise click.ClickException("Exporter YAML must map groups to resource definitions.")


def _serial_config() -> tuple[str, dict]:
    adapters = sorted(Path("/dev/serial/by-id").glob("*"))
    if adapters:
        click.echo("Serial adapters:\n" + "\n".join(str(path) for path in adapters))
    while True:
        path = Path(
            click.prompt(
                "Serial device path",
                type=CheckedText(r"/dev/[a-zA-Z0-9_./:+-]+", "Use a /dev device path."),
            )
        )
        if path.is_char_device() and os.access(path, os.R_OK | os.W_OK):
            break
        click.echo("Connect a serial adapter and check its read/write permissions.", err=True)
    group = click.prompt(
        "Resource group for the DUT",
        default="dut",
        type=CheckedText(r"[a-zA-Z0-9_-]+", "Use letters, numbers, underscores or hyphens."),
    )
    speed = click.prompt("DUT baud rate", default=115200, type=click.IntRange(1, 99999999))
    return group, {group: {"console": {"cls": "RawSerialPort", "port": str(path), "speed": speed}}}


@click.command("setup-exporter")
@click.option(
    "--dashboard", help="Coordinator Web UI origin, for deployment progress and ser2net downloads."
)
def setup_exporter_cmd(dashboard: str | None) -> None:
    """Configure a DUT and install its exporter as a Linux systemd service."""
    if (
        platform.system() != "Linux"
        or not Path("/run/systemd/system").is_dir()
        or os.geteuid() == 0
    ):
        raise click.ClickException(
            "Run on the Linux exporter host as a regular user with sudo access."
        )
    import pwd

    if not shutil.which("sudo") or not shutil.which("systemctl"):
        raise click.ClickException("Both sudo and systemctl are required.")
    if sys.prefix == sys.base_prefix:
        raise click.ClickException(
            "Run setup-exporter from a virtual environment with labgrid-plugins installed."
        )
    bin_dir = Path(sys.executable).absolute().parent
    client = bin_dir / "labgrid-client"
    if not all(os.access(path, os.X_OK) for path in (client, bin_dir / "labgrid-exporter")):
        raise click.ClickException("Install Labgrid in the same virtual environment as adi-lg.")
    default_host = ""
    if dashboard:
        dashboard = dashboard.rstrip("/")
        if not re.fullmatch(rf"https?://{_ADDRESS}(?::[0-9]+)?", dashboard):
            raise click.BadParameter("Use the dashboard origin.", param_hint="--dashboard")
        try:
            origin = urlsplit(dashboard)
            host = origin.hostname
            if origin.port == 0:
                raise ValueError
        except ValueError as exc:
            raise click.BadParameter(
                "Use a valid dashboard origin.", param_hint="--dashboard"
            ) from exc
        default_host = f"[{host}]" if ":" in host else host
    coordinator = click.prompt(
        "Coordinator gRPC host:port",
        default=f"{default_host}:20408" if default_host else None,
        type=CheckedText(rf"{_ADDRESS}:[0-9]{{1,5}}", "Enter a hostname or IP and a gRPC port."),
    )
    if not 1 <= int(coordinator.rsplit(":", 1)[1]) <= 65535:
        raise click.ClickException("The gRPC port must be 1–65535.")
    name = click.prompt(
        "Unique exporter name",
        default=socket.gethostname().split(".")[0].lower(),
        type=CheckedText(_NAME, "Use a lowercase hostname-style name."),
    )
    advertise = click.prompt(
        "Exporter hostname or IP reachable from clients",
        default=socket.getfqdn(),
        type=CheckedText(rf"(?:{_HOST}|[a-fA-F0-9:]+)", "Use a hostname or IP address."),
    )
    user = pwd.getpwuid(os.geteuid()).pw_name
    service = f"labgrid-exporter-{name}.service"
    install_dir = Path.home() / ".local/share/labgrid-exporter" / name
    if (
        install_dir.exists()
        or install_dir.is_symlink()
        or subprocess.run(["systemctl", "cat", service], capture_output=True).returncode == 0
    ):
        raise click.ClickException(
            f"{service} or its configuration already exists. Choose another name."
        )

    source = click.prompt(
        "Existing exporter YAML (Enter to configure a serial DUT)", default="", show_default=False
    )
    data = None
    if source:
        config = Path(source).expanduser().resolve()
        if not config.is_file() or not os.access(config, os.R_OK):
            raise click.ClickException("Choose a readable exporter YAML file.")
        _validate_config(config, name, advertise)
        needs_serial = click.confirm("Does the configuration use serial consoles?", default=True)
    else:
        group, data = _serial_config()
        config = install_dir / "resources.yaml"
        needs_serial = True
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", user) or any(
        not re.fullmatch(_PATH, str(path)) for path in (bin_dir, config)
    ):
        raise click.ClickException(
            "Use a standard Linux username and paths without spaces or systemd specifiers."
        )
    if _resources(client, coordinator, name, all_resources=True):
        raise click.ClickException(f"Exporter {name} already has resources on the coordinator.")

    token = ""
    if dashboard and (
        dashboard.startswith("https://") or click.confirm("Send a deployment token over HTTP?")
    ):
        token = click.prompt(
            "Deployment token (optional)", default="", show_default=False, hide_input=True
        )
    progress = Progress(dashboard or "", name, token, uuid4().hex)
    click.confirm(f"Install and start {service} for {coordinator}?", abort=True)
    _run("sudo", "-v")
    stage = "prepare exporter dependencies"
    progress.report("installer_started", f"Installing Labgrid exporter {name}")
    try:
        executable_path = _serial_path(dashboard) if needs_serial else _SYSTEM_PATH
        if not re.fullmatch(r"[a-zA-Z0-9_/.:+-]+", executable_path):
            raise click.ClickException(
                "The ser2net executable path contains unsupported characters."
            )
        # The upstream exporter imports ADI resource classes from its own venv.
        hook = Path(sysconfig.get_path("purelib")) / "adi_lg_plugins_register.pth"
        hook.write_text("import adi_lg_plugins\n", encoding="utf-8")
        progress.report("packages_installed", "Labgrid and exporter dependencies installed")

        stage = "install systemd service"
        if data is not None:
            install_dir.mkdir(parents=True, mode=0o700)
            config.write_text(yaml.safe_dump(data), encoding="utf-8")
        unit = generate_exporter_service_unit(
            coordinator,
            name,
            config,
            user,
            exporter_bin=str(bin_dir / "labgrid-exporter"),
            advertise=advertise,
            environment_file=f"/etc/labgrid/{name}.env",
            executable_path=executable_path,
        )
        progress.report("setup_started", f"Installing {service}")
        # Keep the install exclusive if two users choose the same service name.
        _run(
            "sudo",
            "bash",
            "-o",
            "noclobber",
            "-c",
            'cat > "/etc/systemd/system/$1"',
            "bash",
            service,
            input=unit,
            text=True,
        )
        _run("sudo", "systemctl", "daemon-reload")
        _run("sudo", "systemctl", "enable", "--now", service)
        stage = "verify resource registration"
        for _ in range(8):
            active = subprocess.run(["systemctl", "is-active", "--quiet", service]).returncode == 0
            if active:
                try:
                    if _resources(client, coordinator, name):
                        break
                except click.ClickException:
                    pass  # A coordinator connection can fail transiently as the service starts.
            time.sleep(2)
        else:
            raise click.ClickException(
                f"Exporter resources did not appear. Check sudo journalctl -u {service}."
            )
    except (OSError, click.ClickException, click.Abort, KeyboardInterrupt) as exc:
        progress.report("failed", f"Exporter setup failed during: {stage}")
        if isinstance(exc, OSError):
            raise click.ClickException(str(exc)) from exc
        raise

    progress.report("exporter_ready", f"{service} is active and resources are visible")
    click.echo(f"Exporter {name} is running. Service: {service}")
    if data is not None:
        click.echo(f"In the dashboard, create a place with match {name}/{group}/*.")
    else:
        click.echo(
            "In the dashboard, open Resources to find this exporter and create a place for each DUT."
        )
