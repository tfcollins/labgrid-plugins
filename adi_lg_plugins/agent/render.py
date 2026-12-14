"""Render a NetBox board spec with the exporter templates, for comparison with the host."""

from __future__ import annotations

import math
import posixpath
import re
from pathlib import Path

import yaml

from adi_lg_plugins.agent.redact import redact as _redact
from adi_lg_plugins.hw_ci.power import POWER_TYPES
from adi_lg_plugins.tools.netbox import client, provision
from adi_lg_plugins.tools.netbox.discover import HostHardware


class RenderError(Exception):
    """The spec could not be rendered. The message never contains rendered text."""


def _power_settings(spec: dict) -> dict:
    """``connections.power[0].settings`` (a ``labgrid_power`` value), or {}."""
    power = (spec.get("connections") or {}).get("power") or []
    settings = (power[0].get("settings") if power else None) or {}
    return settings if isinstance(settings, dict) else {}


_JTAG_SERIAL = re.compile(r"[A-Za-z0-9_-]+")  # as XilinxDeviceJTAG.serial validates


def _vivado_facts(path: str, hardware: HostHardware | None) -> dict:
    """``vivado_version`` and ``xsdb_path`` of the scanned install at ``path``, or {}.

    Only an install the host scan found with its xsdb (``Vitis/bin/xsdb`` beside it, as
    the scan checks) gives them, so a ``vivado_path`` set by hand is never paired with
    another install's facts.
    """
    install = next(
        (v for v in (hardware.vivado if hardware else ()) if v.path == path and v.xsdb), None
    )
    if install is None:
        return {}
    facts = {"xsdb_path": posixpath.join(posixpath.dirname(path), "Vitis", "bin", "xsdb")}
    version = re.search(r"/(\d{4}\.\d+)(?:/|$)", path)
    if version:
        facts["vivado_version"] = version[1]
    return facts


def template_context(spec: dict, hardware: HostHardware | None) -> dict:
    """The variables the exporter templates are rendered with; unset ones are left out.

    Precedence, lowest first: ``setup.defaults``, what the spec's connections give,
    then the board's own ``template_vars``; the host scan fills Vivado facts that are
    still unset (``vivado_path``, then that install's ``vivado_version`` and ``xsdb_path``).
    """
    conns = spec.get("connections") or {}
    ctx: dict = dict((spec.get("setup") or {}).get("defaults") or {})

    derived: dict = {
        "chip": spec.get("chip"),
        "carrier": spec.get("carrier"),
        "target_ip": spec.get("target_ip"),
        "serial_port": (conns.get("uart") or {}).get("serial_path"),
    }
    jtag = conns.get("jtag")
    if isinstance(jtag, dict):
        derived["jtag"] = True  # soc-sdmux exports JTAG and Vivado only for such a board
        serial = jtag.get("serial_path")
        if serial not in (None, ""):
            # Only a cable serial XilinxDeviceJTAG accepts. Dropping anything else would
            # unpin the cable on a host with several, so the board fails to render instead.
            if not _JTAG_SERIAL.fullmatch(str(serial)):
                raise RenderError("JTAG serial_path is not a cable serial")
            derived["jtag_serial"] = str(serial)
    sd = (conns.get("sd") or {}).get("settings") or {}
    derived["sdmux_path"] = sd.get("sdmux_path")
    derived["boot_partition"] = sd.get("boot_partition")
    derived["use_with_sdmux"] = sd.get("use_with_sdmux")

    found = client.power_answers(_power_settings(spec))
    if found:
        key, answers = found
        derived["power"] = key
        derived.update(answers)
        power = POWER_TYPES[key]
        entry = (conns.get("power") or [{}])[0]
        if entry.get("outlet"):
            value = client.outlet_answer(
                power, str(entry["outlet"]), int(entry.get("outlets") or 1)
            )
            if value is not None and power.outlet_field is not None:
                derived[power.outlet_field.var] = value

    for name, path in (spec.get("boot_files") or {}).items():
        if name.startswith("kuiper_"):
            derived[name] = path

    ctx.update({k: v for k, v in derived.items() if v not in (None, "")})
    ctx.update(spec.get("template_vars") or {})
    if "vivado_path" not in ctx and hardware is not None and hardware.vivado_path:
        ctx["vivado_path"] = hardware.vivado_path
    if ctx.get("vivado_path"):
        for key, value in _vivado_facts(str(ctx["vivado_path"]), hardware).items():
            ctx.setdefault(key, value)
    _check_numbers(ctx)
    return ctx


def _set(value) -> bool:
    return value not in (None, "")


def _check_numbers(ctx: dict) -> None:
    """Refuse numbers Jinja's ``| float`` / ``| int`` would silently turn into 0.

    A mistyped Home Assistant ``delay`` would otherwise power-cycle with no pause, and a
    bad ``tftp_port`` serve on port 0. The message names the key, never the value.
    """
    power = POWER_TYPES.get(ctx.get("power"))
    for f in power.fields if power else ():
        if f.kind == "float" and _set(ctx.get(f.var)):
            try:
                number = float(ctx[f.var])
            except (TypeError, ValueError):
                number = None
            if (
                isinstance(ctx[f.var], bool)
                or number is None
                or not math.isfinite(number)
                or number < 0
            ):
                raise RenderError(f"power setting {f.param} is not a number of seconds")
    port = ctx.get("tftp_port")
    if _set(port):
        text = str(port).strip()
        if isinstance(port, bool) or not text.isdigit() or not 1 <= int(text) <= 65535:
            raise RenderError("template var tftp_port is not a port number (1-65535)")


def _template_path(spec: dict, exporter_configs_dir: Path) -> Path:
    setup = spec.get("setup")
    if not setup or not setup.get("template"):
        raise RenderError("board has no setup")
    path = Path(exporter_configs_dir) / "templates" / f"{setup['template']}.yaml"
    if not path.is_file():
        raise RenderError(f"template {setup['template']} not found")
    return path


def render_spec(
    spec: dict,
    hardware: HostHardware | None,
    exporter_configs_dir: Path,
    redact: bool = True,
) -> dict[str, dict]:
    """The exporter groups the spec describes. Raises :class:`RenderError`.

    Secret-keyed values are replaced by ``<redacted>`` unless ``redact`` is false (the
    ``agent render`` command, whose output goes to the operator; credentials are only
    ever ``{{ env["VAR"] }}`` references in a rendered spec, never values).
    """
    path = _template_path(spec, exporter_configs_dir)
    context = template_context(spec, hardware)  # raises RenderError itself, names only
    try:
        text = provision.render_text(path, context, sandboxed=True)
    except RuntimeError as e:  # missing field / unknown include: names, never rendered text
        raise RenderError(str(e)) from e
    except Exception as e:  # noqa: BLE001 - sandbox or syntax errors may quote template text
        raise RenderError(f"template {path.name} did not render: {type(e).__name__}") from e
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise RenderError(f"rendered {path.name} is not YAML: {type(e).__name__}") from e
    if not isinstance(data, dict):
        raise RenderError(f"rendered {path.name} is not a mapping of groups")
    return {str(g): (_redact(r) if redact else r) for g, r in data.items() if isinstance(r, dict)}


def expected_tags(spec: dict) -> dict[str, str]:
    """The place tags the spec implies: its own plus the power driver's."""
    tags = dict(spec.get("tags") or {})
    found = client.power_answers(_power_settings(spec))
    if found:
        tags.update(provision.power_tags(found[0]))
    return tags
