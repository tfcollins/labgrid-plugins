"""Render a NetBox board spec with the exporter templates, for comparison with the host."""

from __future__ import annotations

from pathlib import Path

import yaml

from adi_lg_plugins.agent.redact import redact
from adi_lg_plugins.hw_ci.power import POWER_TYPES
from adi_lg_plugins.tools.netbox import client, provision
from adi_lg_plugins.tools.netbox.discover import HostHardware


class RenderError(Exception):
    """The spec could not be rendered. The message never contains rendered text."""


def _power_settings(spec: dict) -> dict:
    """``connections.power[0].settings``, with the contract's ``model``/``entity`` spellings
    read as labgrid_power's ``type``/``entity_id``."""
    power = (spec.get("connections") or {}).get("power") or []
    settings = (power[0].get("settings") if power else None) or {}
    if not isinstance(settings, dict):
        return {}
    settings = dict(settings)
    if "type" not in settings and "model" in settings:
        settings["type"] = settings.pop("model")
    if "entity_id" not in settings and "entity" in settings:
        settings["entity_id"] = settings.pop("entity")
    return settings


def template_context(spec: dict, hardware: HostHardware | None) -> dict:
    """The variables the exporter templates are rendered with; unset ones are left out.

    Precedence, lowest first: ``setup.defaults``, what the spec's connections give,
    then the board's own ``template_vars``.
    """
    conns = spec.get("connections") or {}
    ctx: dict = dict((spec.get("setup") or {}).get("defaults") or {})

    derived: dict = {
        "chip": spec.get("chip"),
        "carrier": spec.get("carrier"),
        "target_ip": spec.get("target_ip"),
        "serial_port": (conns.get("uart") or {}).get("serial_path"),
    }
    sd = (conns.get("sd") or {}).get("settings") or {}
    derived["sdmux_path"] = sd.get("sdmux_path")
    derived["boot_partition"] = sd.get("boot_partition")

    found = client.power_answers(_power_settings(spec))
    if found:
        key, answers = found
        derived["power"] = key
        derived.update(answers)
        power = POWER_TYPES[key]
        outlets = conns.get("power") or []
        outlet = outlets[0].get("outlet")
        if outlet:
            value = client.outlet_answer(power, str(outlet), len(outlets))
            if value is not None and power.outlet_field is not None:
                derived[power.outlet_field.var] = value

    for name, path in (spec.get("boot_files") or {}).items():
        if name.startswith("kuiper_"):
            derived[name] = path

    ctx.update({k: v for k, v in derived.items() if v not in (None, "")})
    ctx.update(spec.get("template_vars") or {})
    if "vivado_path" not in ctx and hardware is not None and hardware.vivado_path:
        ctx["vivado_path"] = hardware.vivado_path
    return ctx


def _template_path(spec: dict, exporter_configs_dir: Path) -> Path:
    setup = spec.get("setup")
    if not setup or not setup.get("template"):
        raise RenderError("board has no setup")
    name = setup["template"]
    base = Path(exporter_configs_dir) / "templates"
    for candidate in (name, name.removesuffix(".j2")):
        path = base / candidate
        if path.is_file():
            return path
    raise RenderError(f"template {name} not found")


def render_spec(
    spec: dict, hardware: HostHardware | None, exporter_configs_dir: Path
) -> dict[str, dict]:
    """The exporter groups the spec describes, redacted. Raises :class:`RenderError`."""
    path = _template_path(spec, exporter_configs_dir)
    try:
        text = provision.render_text(path, template_context(spec, hardware), sandboxed=True)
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
    return {str(g): redact(r) for g, r in data.items() if isinstance(r, dict)}


def expected_tags(spec: dict) -> dict[str, str]:
    """The place tags the spec implies: its own plus the power driver's."""
    tags = dict(spec.get("tags") or {})
    found = client.power_answers(_power_settings(spec))
    if found:
        tags.update(provision.power_tags(found[0]))
    return tags
