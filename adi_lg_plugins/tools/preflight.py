"""Read-only environment diagnostics for agents and CI runners.

The commands in this module deliberately do not acquire places, activate drivers,
or change target state. They make the two common setup mistakes explicit: running
the wrong ``labgrid-client`` and omitting ``imports: [adi_lg_plugins]`` from a
labgrid environment.
"""

from __future__ import annotations

import importlib.metadata
import json
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import click
import yaml


@dataclass(frozen=True)
class Check:
    """A single diagnostic result."""

    name: str
    status: str
    detail: str


def find_labgrid_client() -> Path | None:
    """Prefer the client installed beside the active interpreter."""
    adjacent = Path(sys.executable).parent / "labgrid-client"
    if adjacent.is_file() and adjacent.exists():
        return adjacent
    discovered = shutil.which("labgrid-client")
    return Path(discovered) if discovered else None


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _probe_plugin_import() -> Check:
    """Probe package registration in a fresh active-interpreter process."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", "import adi_lg_plugins"],
            capture_output=True,
            check=False,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("plugin-import", "FAIL", f"could not start probe: {exc}")
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()[-1:]
        return Check("plugin-import", "FAIL", detail[0] if detail else "plugin import failed")
    return Check("plugin-import", "PASS", "fresh interpreter imported and registered ADI plugins")


def collect_doctor_checks() -> list[Check]:
    """Collect local read-only package and client checks."""
    checks = [
        Check("python", "PASS", sys.executable),
        Check(
            "labgrid",
            "PASS" if _package_version("labgrid") else "FAIL",
            _package_version("labgrid") or "not installed in the active interpreter",
        ),
        Check(
            "adi-labgrid-plugins",
            "PASS" if _package_version("labgrid-plugins") else "FAIL",
            _package_version("labgrid-plugins") or "not installed in the active interpreter",
        ),
    ]
    client = find_labgrid_client()
    expected_dir = Path(sys.executable).parent
    if client is None:
        checks.append(Check("labgrid-client", "FAIL", "not found beside active Python or on PATH"))
    elif client.parent != expected_dir:
        checks.append(
            Check(
                "labgrid-client",
                "WARN",
                f"{client} (not beside active Python: {expected_dir})",
            )
        )
    else:
        checks.append(Check("labgrid-client", "PASS", str(client)))

    checks.append(_probe_plugin_import())
    return checks


def _format(checks: list[Check]) -> str:
    width = max(len(check.name) for check in checks)
    return "\n".join(f"{c.status:<4}  {c.name:<{width}}  {c.detail}" for c in checks)


def validate_environment(path: Path, target_name: str | None = None) -> list[Check]:
    """Statically validate a labgrid environment without importing its modules."""
    try:
        config: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return [Check("yaml", "FAIL", f"{type(exc).__name__}: {exc}")]

    if not isinstance(config, dict):
        return [Check("yaml", "FAIL", "top-level document must be a mapping")]

    checks: list[Check] = [Check("yaml", "PASS", str(path))]
    imports = config.get("imports", [])
    if not isinstance(imports, list):
        checks.append(Check("imports", "FAIL", "must be a YAML list containing adi_lg_plugins"))
    elif "adi_lg_plugins" not in imports:
        checks.append(
            Check(
                "imports",
                "FAIL",
                "missing adi_lg_plugins; add imports: [adi_lg_plugins] at top level",
            )
        )
    else:
        checks.append(Check("imports", "PASS", "adi_lg_plugins registered"))

    targets = config.get("targets")
    if not isinstance(targets, dict) or not targets:
        checks.append(Check("targets", "FAIL", "missing or empty targets mapping"))
        return checks
    if target_name and target_name not in targets:
        checks.append(
            Check("target", "FAIL", f"{target_name!r} not in targets: {', '.join(targets)}")
        )
    else:
        checks.append(Check("target", "PASS", target_name or f"{len(targets)} target(s)"))

    for name, target in targets.items():
        if not isinstance(target, dict):
            checks.append(Check("target-shape", "FAIL", f"target {name!r} must be a mapping"))
            return checks
    checks.append(Check("target-shape", "PASS", "target mappings are statically well-formed"))
    return checks


@click.command(name="doctor")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON for CI or agents.")
def doctor_cmd(json_output: bool) -> None:
    """Check local plugin/client setup without contacting or acquiring hardware."""
    checks = collect_doctor_checks()
    if json_output:
        click.echo(json.dumps([asdict(check) for check in checks], indent=2))
    else:
        click.echo(_format(checks))
    if any(check.status == "FAIL" for check in checks):
        raise click.ClickException("local preflight failed")


@click.command(name="validate-env")
@click.argument("config", type=click.Path(exists=True, path_type=Path))
@click.option("--target", help="Require this target to exist.")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON for CI or agents.")
def validate_env_cmd(config: Path, target: str | None, json_output: bool) -> None:
    """Statically validate a labgrid YAML file without importing it or touching hardware."""
    checks = validate_environment(config, target)
    if json_output:
        click.echo(json.dumps([asdict(check) for check in checks], indent=2))
    else:
        click.echo(_format(checks))
    if any(check.status == "FAIL" for check in checks):
        raise click.ClickException("environment validation failed")


_READ_ONLY_CLIENT_COMMANDS = {"places", "resources", "reservations", "show", "who"}
_CLIENT_OPTIONS_WITH_VALUE = {"-x", "--coordinator", "-p", "--place"}


def _read_only_client_args(args: list[str]) -> bool:
    """Allow only inspection commands and the coordinator/place selectors."""
    remaining = list(args)
    while remaining and remaining[0].startswith("-"):
        option = remaining.pop(0)
        if option in {"-h", "--help", "-v", "--verbose"}:
            continue
        if option in _CLIENT_OPTIONS_WITH_VALUE and remaining:
            remaining.pop(0)
            continue
        return False
    return not remaining or (len(remaining) == 1 and remaining[0] in _READ_ONLY_CLIENT_COMMANDS)


@click.command(
    name="client", context_settings={"ignore_unknown_options": True, "allow_extra_args": True}
)
@click.pass_context
def client_cmd(ctx: click.Context) -> None:
    """Run an inspection-only labgrid client command from the active Python environment."""
    if not _read_only_client_args(ctx.args):
        raise click.ClickException(
            "only read-only labgrid-client commands are allowed: places, resources, reservations, show, who"
        )
    client = find_labgrid_client()
    if client is None:
        raise click.ClickException(
            "labgrid-client is not installed; install labgrid in this Python environment"
        )
    result = subprocess.run([str(client), *ctx.args], check=False)
    raise SystemExit(result.returncode)
