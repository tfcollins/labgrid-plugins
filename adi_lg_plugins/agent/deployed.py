"""The exporter configs this host runs, rendered safely and redacted.

Read-only: lists directories and reads unit files and configs. It never opens a
device node and never reads real environment variables, so a config's
``{{ env["X"] }}`` lookups stay as placeholder text.

The search rules mirror ``adi_lg_plugins.tools.netbox.discover.PROBE`` (a string run
remotely, so it can't be imported): ``/etc/labgrid/**/*.yaml`` plus the ``.yaml`` paths
that ``labgrid-exporter`` units in ``/etc/systemd/system`` and
``/home/*/.config/systemd/user`` name, with ``%h`` expanded.
"""

from __future__ import annotations

import glob
import os
import re
import shlex
import socket
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

import jinja2
import yaml

from adi_lg_plugins.agent.redact import redact
from adi_lg_plugins.tools.netbox.provision import _ExporterEnv


@dataclass(frozen=True)
class DeployedConfig:
    path: str  # as on the host (without any test ``root`` prefix)
    exporter: str | None  # None when no unit names this config
    groups: dict[str, dict] = field(default_factory=dict)  # group -> resources, redacted
    error: str | None = None


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def _exec_start(text: str) -> list[str]:
    """Argument lists of the unit's ExecStart lines that run labgrid-exporter."""
    out = []
    # join backslash continuations
    for line in re.sub(r"\\\r?\n", " ", text).splitlines():
        line = line.strip()
        if not line.startswith("ExecStart="):
            continue
        cmd = line.split("=", 1)[1].lstrip("-@+!: ")
        try:
            argv = shlex.split(cmd)
        except ValueError:
            argv = cmd.split()
        if any("labgrid-exporter" in a for a in argv[:1]) or "labgrid-exporter" in cmd:
            out.append(argv)
    return out


def _exporter_name(argv: list[str], default: str) -> str:
    for i, a in enumerate(argv):
        if a in ("-n", "--name") and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--name="):
            return a.split("=", 1)[1]
    return default


def _unit_configs(root: str, hostname: str) -> dict[str, str]:
    """{config path: exporter name} for configs that labgrid-exporter units run."""
    units = sorted(glob.glob(root + "/etc/systemd/system/*.service"))
    units += sorted(glob.glob(root + "/home/*/.config/systemd/user/*.service"))
    named: dict[str, str] = {}
    for unit in units:
        unit_path = unit[len(root) :]
        text = _read(unit)
        if "labgrid-exporter" not in text:
            continue
        if "/.config/systemd/user/" in unit_path:
            text = text.replace("%h", unit_path.split("/.config/")[0])
        for argv in _exec_start(text):
            yamls = [a for a in argv if re.fullmatch(r"/[^\s'\"]+\.ya?ml", a)]
            if yamls:  # the config is the last positional .yaml argument
                named.setdefault(yamls[-1], _exporter_name(argv, hostname))
    return named


def _load(root: str, path: str) -> tuple[dict[str, dict], str | None]:
    host_path = root + path
    try:
        # Same rendering as labgrid's ResourceConfig.
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(os.path.dirname(host_path)),
            line_statement_prefix="#",
            line_comment_prefix="##",
        )
        rendered = env.get_template(os.path.basename(host_path)).render(env=_ExporterEnv())
        data = yaml.safe_load(rendered)
    except Exception as e:  # noqa: BLE001 - one bad config must not stop the rest
        return {}, f"{type(e).__name__}: {e}"
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return {}, "config is not a mapping of groups"
    return {str(g): redact(r if isinstance(r, dict) else {}) for g, r in data.items()}, None


def find_deployed(root: str = "", hostname: str | None = None) -> list[DeployedConfig]:
    """Every exporter config on this host. ``root`` prefixes paths read (tests use a fake tree)."""
    root = root.rstrip("/")
    hostname = hostname or socket.gethostname()
    named = _unit_configs(root, hostname)
    paths = {p[len(root) :] for p in glob.glob(root + "/etc/labgrid/**/*.yaml", recursive=True)}
    paths |= set(named)
    result = []
    for path in sorted(paths):
        groups, error = _load(root, path)
        result.append(DeployedConfig(path, named.get(path), groups, error))
    return result


def config_for_place(
    place: dict, deployed: list[DeployedConfig]
) -> tuple[DeployedConfig, list[str]] | None:
    """The config (and its matching group names) a coordinator place's matches point at."""
    for match in place.get("matches") or []:
        exporter, pattern = match.get("exporter"), match.get("group") or "*"
        for cfg in deployed:
            if cfg.exporter is None or exporter is None:
                continue
            if not fnmatchcase(cfg.exporter, exporter):
                continue
            groups = [g for g in cfg.groups if fnmatchcase(g, pattern)]
            if groups:
                return cfg, groups
    return None
