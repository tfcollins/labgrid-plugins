"""The exporter configs this host runs, rendered safely and redacted.

Read-only: lists directories, reads unit files, their ``EnvironmentFile=`` files and the
configs, and asks ``systemctl [--user] is-active`` about exporter units. It never opens a
device node and never reads real environment variables, so a config's ``{{ env["X"] }}``
lookups stay as placeholder text. Environment file values are used only to expand
``$VAR``/``${VAR}`` in a unit and never leave this module.

Configs: ``/etc/labgrid/**/*.yaml`` plus the ``.yaml`` paths that ``labgrid-exporter`` units
in ``/etc/systemd/system`` and ``/home/*/.config/systemd/user`` name, after expanding
``%h``, ``%H``, ``%l`` and the unit's environment (``adi_lg_plugins.tools.netbox.discover.PROBE``
uses the same globs on the raw unit text, without that expansion). Plus the agent's generated
per-board configs ``/var/lib/labgrid/<board>.yaml``, run by instances of the template unit
``labgrid-exporter@.service`` as exporter ``dut-<board>`` (the template itself is skipped: its
``-n dut-%i`` names no single exporter).
"""

from __future__ import annotations

import glob
import logging
import os
import pwd
import re
import shlex
import socket
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

import jinja2
import jinja2.sandbox
import yaml

from adi_lg_plugins.agent.redact import redact
from adi_lg_plugins.tools.netbox.provision import _ExporterEnv

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeployedConfig:
    path: str  # as on the host (without any test ``root`` prefix)
    exporter: str | None  # None when no unit names this config
    groups: dict[str, dict] = field(default_factory=dict)  # group -> resources, redacted
    error: str | None = None
    # Whether the unit that names this config is running: None when unknown or no unit.
    # Internal only (the report's ``configs`` entries stay path/exporter/groups).
    active: bool | None = None
    # The systemd unit file name that runs this config (``labgrid-exporter.service``); None when
    # no unit names it. A unit under ``/home/*/.config/systemd/user`` is a user unit.
    unit: str | None = None
    # Whether ``unit`` is a systemd user unit (the agent never switches one: R13).
    user_unit: bool = False


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


# Same pattern as discover.PROBE: any .yaml path anywhere in a unit that runs labgrid-exporter.
_YAML_PATH = re.compile(r"/[^\s'\"]+\.ya?ml")
# The labgrid-exporter program on an ExecStart line: the name options come after it.
_PROGRAM = re.compile(r"(?:^|[\s/'\"=])labgrid-exporter(?=$|[\s'\"])")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")

# is_active(unit file name, user home or None for a system unit) -> True/False/None (unknown)
IsActive = Callable[[str, "str | None"], "bool | None"]


def _parse_env_file(text: str) -> dict[str, str]:
    """KEY=VALUE lines (systemd EnvironmentFile=); comments and blank lines ignored."""
    env: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            env[key] = value
    return env


def _directive_values(text: str, key: str) -> list[str]:
    prefix = key + "="
    return [
        line.strip()[len(prefix) :].strip()
        for line in text.splitlines()
        if line.strip().startswith(prefix)
    ]


def _unit_env(root: str, text: str) -> tuple[dict[str, str], list[str]]:
    """The unit's Environment= and EnvironmentFile= variables, and the problems reading them.

    The values are used only to expand ``$VAR`` in the unit: they may hold secrets, so they
    never leave this function except as the expanded unit text, of which only config paths
    and the exporter name are kept.
    """
    env: dict[str, str] = {}
    problems: list[str] = []  # paths and reasons only
    for value in _directive_values(text, "Environment"):
        try:
            words = shlex.split(value)
        except ValueError:
            problems.append("an Environment= line could not be parsed")
            continue
        for word in words:
            if "=" in word:
                k, v = word.split("=", 1)
                env[k] = v
    for value in _directive_values(text, "EnvironmentFile"):
        optional = value.startswith("-")
        path = value.lstrip("-").strip()
        if not path:
            continue
        try:
            with open(root + path, encoding="utf-8") as f:
                env.update(_parse_env_file(f.read()))
        except FileNotFoundError:
            if not optional:  # systemd would refuse to start the unit
                problems.append(f"EnvironmentFile {path} is missing")
        except (OSError, UnicodeDecodeError) as e:
            # e.g. 0600 root: systemd reads it as root, this agent runs as a user
            problems.append(f"EnvironmentFile {path} is not readable ({type(e).__name__})")
    return env, problems


def _expand(text: str, env: dict[str, str], complete: bool) -> str:
    """systemd-style ``${VAR}`` / ``$VAR`` substitution.

    An unset variable is empty (as systemd does) when every environment file was read;
    otherwise it stays as text, so a name built from it is recognisably unresolved.
    """

    def sub(m: re.Match) -> str:
        key = m.group(1) or m.group(2)
        if key in env:
            value = env[key]
            # ${VAR} is one word, $VAR splits on whitespace (systemd's rule)
            return shlex.quote(value) if m.group(1) else value
        return "''" if complete else m.group(0)

    return _VAR.sub(sub, text)


def _exporter_name(text: str, hostname: str) -> str | None:
    """The ``-n``/``--name`` given to labgrid-exporter on an ExecStart line, else ``hostname``.

    Only options after the ``labgrid-exporter`` token count (``nice -n 10`` is not a name).
    None when the name comes from a variable that could not be resolved.
    """
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("ExecStart="):
            continue
        m = _PROGRAM.search(line)
        if not m:
            continue
        tail = line[m.end() :]
        try:
            words = shlex.split(tail)
        except ValueError:  # e.g. the closing quote of ``sh -c "labgrid-exporter ..."``
            words = tail.replace('"', " ").replace("'", " ").split()
        for i, word in enumerate(words):
            value = None
            if word in ("-n", "--name"):
                value = words[i + 1] if i + 1 < len(words) else ""
            elif word.startswith("--name="):
                value = word[len("--name=") :]
            elif word.startswith("-n") and len(word) > 2 and not word.startswith("--"):
                value = word[2:]
            if value is None:
                continue
            if "$" in value or "%" in value:
                return None  # an unresolved variable or a systemd specifier such as %i
            return value or hostname  # labgrid: ``args.name or gethostname()``
        return hostname
    return hostname


def systemctl_is_active(unit: str, user_home: str | None) -> bool | None:
    """Read-only ``systemctl [--user] is-active``; None when it cannot be known.

    A user unit is only asked about for the running user (another user's manager is
    not reachable without privileges).
    """
    if "@." in unit:
        return None  # a template; its instances are not known here
    cmd = ["systemctl", "is-active", unit]
    env = None
    if user_home is not None:
        try:
            me = pwd.getpwuid(os.getuid())
        except KeyError:
            return None
        if os.path.realpath(user_home) != os.path.realpath(me.pw_dir):
            return None
        cmd = ["systemctl", "--user", "is-active", unit]
        env = dict(os.environ)
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    try:
        r = subprocess.run(  # noqa: S603 - fixed argv, read-only query
            cmd, capture_output=True, text=True, timeout=10, env=env, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    state = (r.stdout or "").strip().splitlines()
    state = state[0].strip() if state else ""
    if state in ("active", "activating", "reloading", "refreshing"):
        return True
    if state in ("inactive", "failed", "deactivating", "dead"):
        return False
    return None


def _unknown_activity(unit: str, user_home: str | None) -> bool | None:
    return None


GENERATED_DIR = "/var/lib/labgrid"  # the agent's generated configs (``apply.LABGRID_DIR``)


def _unit_configs(
    root: str, hostname: str, is_active: IsActive, problems: list[str]
) -> dict[str, tuple[str | None, bool | None, str, bool]]:
    """{config path: (exporter name, unit active, unit file name, user unit)} for exporter units.

    Units whose exporter name can't be worked out are added to ``problems`` (unit and
    environment file paths only, never values).
    """
    units = sorted(glob.glob(root + "/etc/systemd/system/*.service"))
    units += sorted(glob.glob(root + "/home/*/.config/systemd/user/*.service"))
    named: dict[str, tuple[str | None, bool | None, str, bool]] = {}
    for unit in units:
        unit_path = unit[len(root) :]
        if "@." in os.path.basename(unit_path):
            continue  # a template: its instances are found from the generated configs
        text = _read(unit)
        if "labgrid-exporter" not in text:
            continue
        text = text.replace("\\\n", " ")  # line continuations
        user_home = None
        if "/.config/systemd/user/" in unit_path:
            user_home = unit_path.split("/.config/")[0]
            text = text.replace("%h", user_home)
        # systemd's host name specifiers (e.g. ``-n %H-hdl-builder``); %i and others stay
        text = text.replace("%H", hostname).replace("%l", hostname.split(".")[0])
        env, env_problems = _unit_env(root, text)
        text = _expand(text, env, not env_problems)
        name = _exporter_name(text, hostname)
        if name is None or "${" in text:
            # its places can't be matched, and an unexpanded ${VAR} may hide its config path
            why = "; ".join(env_problems) or "it uses a systemd specifier or an unset variable"
            problems.append(f"{unit_path}: exporter name or config not known: {why}")
            log.warning("%s", problems[-1])
        unit_file = os.path.basename(unit_path)
        active = is_active(unit_file, user_home)
        for path in _YAML_PATH.findall(text):
            # an active unit's claim on a path wins over an inactive or unknown one
            if path not in named or (active and not named[path][1]):
                named[path] = (name, active, unit_file, user_home is not None)
    return named


def _generated_configs(root: str, is_active: IsActive) -> dict[str, tuple]:
    """``/var/lib/labgrid/<board>.yaml`` -> (``dut-<board>``, active, unit, False).

    The names are fixed (the template unit runs ``-n dut-%i /var/lib/labgrid/%i.yaml``).
    ``<board>.handmade.yaml`` is a saved hand group, not a config any exporter runs.
    """
    out: dict[str, tuple] = {}
    for found in sorted(glob.glob(root + GENERATED_DIR + "/*.yaml")):
        name = os.path.basename(found)
        if name.startswith(".") or name.endswith(".handmade.yaml"):
            continue
        board = name[: -len(".yaml")]
        unit = f"labgrid-exporter@{board}.service"
        out[GENERATED_DIR + "/" + name] = (f"dut-{board}", is_active(unit, None), unit, False)
    return out


def _safe_error(e: Exception) -> str:
    """Type name and position only: any message text may quote config secrets."""
    kind = type(e).__name__
    mark = getattr(e, "problem_mark", None)
    if mark is not None:
        return f"{kind} at line {mark.line + 1}, column {mark.column + 1}"
    lineno = getattr(e, "lineno", None)
    return f"{kind} at line {lineno}" if lineno else kind


def _load(root: str, path: str) -> tuple[dict[str, dict], str | None]:
    host_path = root + path
    try:
        # Same rendering as labgrid's ResourceConfig.
        env = jinja2.sandbox.SandboxedEnvironment(
            loader=jinja2.FileSystemLoader(os.path.dirname(host_path)),
            line_statement_prefix="#",
            line_comment_prefix="##",
        )
        rendered = env.get_template(os.path.basename(host_path)).render(env=_ExporterEnv())
        data = yaml.safe_load(rendered)
    except Exception as e:  # noqa: BLE001 - one bad config must not stop the rest
        return {}, _safe_error(e)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return {}, "config is not a mapping of groups"
    return {
        str(g): _group_resources(redact(r) if isinstance(r, dict) else {}) for g, r in data.items()
    }, None


def _group_resources(group: dict) -> dict[str, dict]:
    """{resource class: params} for one group, following labgrid's exporter rules.

    ``location`` is group metadata, not a resource, and a ``None`` entry is skipped (both as
    in ``labgrid.remote.exporter``). A resource's class is its ``cls`` parameter, else its
    name, so a named resource (``sc-port: {cls: NetworkService, ...}``) is keyed by its class
    with ``cls`` removed from the params. Two resources of one class cannot share a key: the
    first takes the class key and each later one keeps its own name (made unique) with
    ``cls`` left in its params, which every consumer (``checks._by_class``,
    ``propose._resources``) resolves to the same class, so none is dropped silently.
    """
    out: dict[str, dict] = {}
    for name, params in group.items():
        name = str(name)
        if name == "location" or params is None:
            continue
        params = dict(params) if isinstance(params, dict) else {}
        cls = str(params.get("cls", name))
        if cls not in out:
            out[cls] = {k: v for k, v in params.items() if k != "cls"}
            continue
        key, n = name, 2
        while key in out:
            key, n = f"{name}#{n}", n + 1
        out[key] = {**params, "cls": cls}
    return out


def find_deployed(
    root: str = "",
    hostname: str | None = None,
    is_active: IsActive | None = None,
    problems: list[str] | None = None,
) -> list[DeployedConfig]:
    """Every exporter config on this host. ``root`` prefixes paths read (tests use a fake tree).

    ``hostname`` is the exporter name of a unit without ``-n`` (labgrid's default: the full
    ``socket.gethostname()``). ``is_active`` says whether a unit runs; it defaults to asking
    systemctl, or to "unknown" for every unit when ``root`` is set. Units whose exporter
    name or config path could not be worked out are appended to ``problems``.
    """
    root = root.rstrip("/")
    hostname = hostname or socket.gethostname()
    if is_active is None:
        is_active = _unknown_activity if root else systemctl_is_active
    named = _unit_configs(root, hostname, is_active, problems if problems is not None else [])
    named.update(_generated_configs(root, is_active))
    paths = {p[len(root) :] for p in glob.glob(root + "/etc/labgrid/**/*.yaml", recursive=True)}
    paths |= set(named)
    result = []
    for path in sorted(paths):
        groups, error = _load(root, path)
        name, active, unit, user_unit = named.get(path, (None, None, None, False))
        result.append(DeployedConfig(path, name, groups, error, active, unit, user_unit))
    return result


def selectable(deployed: list[DeployedConfig]) -> list[DeployedConfig]:
    """The configs to pick boards from: when several claim one exporter name, the active ones.

    Configs whose unit is known to be inactive drop out only when another config with the
    same exporter name is active (or of unknown state); a lone config is always kept.
    """
    by_name: dict[str, list[DeployedConfig]] = {}
    for d in deployed:
        if d.exporter is not None:
            by_name.setdefault(d.exporter, []).append(d)
    dropped: set[int] = set()
    for claims in by_name.values():
        if len(claims) < 2:
            continue
        if any(d.active is True for d in claims):
            keep = [d for d in claims if d.active is True]
        else:
            keep = [d for d in claims if d.active is not False] or claims
        dropped |= {id(d) for d in claims if not any(d is k for k in keep)}
    return [d for d in deployed if id(d) not in dropped]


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
