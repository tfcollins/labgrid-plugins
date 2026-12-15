"""Proposed NetBox changes: what the host runs that NetBox does not yet say.

Pure: takes the NetBox board spec, the deployed exporter config and the coordinator
place, returns proposals. A person reviews them in NetBox, which applies the ops only
while each op's ``before`` still matches the live value. Nothing here writes anywhere.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from dataclasses import dataclass, field
from pathlib import Path

import attr

from adi_lg_plugins.agent.deployed import DeployedConfig
from adi_lg_plugins.agent.redact import SECRET_KEY, redact
from adi_lg_plugins.agent.render import RenderError, render_spec
from adi_lg_plugins.resources.homeassistant import HomeAssistantOutlet
from adi_lg_plugins.tools.netbox.discover import HostHardware
from adi_lg_plugins.tools.netbox.provision import template_resources

# Tags computed from NetBox facts. Twin of netbox-dut netbox_dut/spec.py COMPUTED_TAGS; keep in step.
COMPUTED_TAGS = ("boot-strategy", "carrier", "daughter-board", "runner", "board-location")
_NOT_EXTRA_TAGS = {*COMPUTED_TAGS, "power-driver", "power-output-driver"}
DEFAULT_PREFIX = 22  # the homelab LAN; NetBox keeps the prefix of an existing primary IP


@dataclass
class Proposal:
    board: str
    kind: str
    summary: str
    found: dict = field(default_factory=dict)  # what the host runs
    netbox: dict = field(default_factory=dict)  # what NetBox says
    ops: list[dict] = field(default_factory=list)
    applicable: bool = False

    @property
    def fingerprint(self) -> str:
        # Hash the redacted values: a hash of a raw secret must never leave the host.
        blob = [self.board, self.kind, redact(self.ops), redact(self.found)]
        return hashlib.sha256(json.dumps(blob, sort_keys=True).encode()).hexdigest()

    def payload(self) -> dict:
        return {
            "board": self.board,
            "kind": self.kind,
            "fingerprint": self.fingerprint,
            "summary": self.summary,
            "found": redact(self.found),
            "netbox": redact(self.netbox),
            "ops": redact(self.ops),
            "applicable": self.applicable,
        }


def _power_classes(exporter_configs_dir: Path) -> set[str]:
    classes: set[str] = set()
    for path in sorted((Path(exporter_configs_dir) / "templates" / "power").glob("*.yaml")):
        classes |= template_resources(path)
    return classes


def guess_setup(
    resource_classes: set[str],
    boot_strategy: str | None,
    setups: list[dict],
    exporter_configs_dir: Path,
) -> str | None:
    """Slug of the best-fitting setup, or None.

    Candidates are setups whose ``boot_strategy`` equals the place's ``boot-strategy`` tag and
    whose template resources, minus the power classes, are a subset of the deployed resource
    classes (a host may export more than a template needs, e.g. an SD mux beside JTAG). The
    candidate with the most template resources wins; ties go to the lowest slug.
    """
    deployed = set(resource_classes)
    if not boot_strategy or not deployed - _power_classes(exporter_configs_dir):
        return None
    power = _power_classes(exporter_configs_dir)
    best: tuple[int, str] | None = None
    for setup in setups:
        if setup.get("boot_strategy") != boot_strategy:
            continue
        path = Path(exporter_configs_dir) / "templates" / f"{setup['template']}.yaml"
        if not path.is_file():
            continue
        needed = template_resources(path) - power
        if not needed <= deployed:
            continue
        rank = (-len(needed), setup["slug"])
        if best is None or rank < best:
            best = rank
    return best[1] if best else None


def _resources(deployed: DeployedConfig | None, groups: list[str]) -> dict[str, dict]:
    """{resource class: params} over the board's groups."""
    found: dict[str, dict] = {}
    if deployed is None:
        return found
    for group in groups:
        for name, params in (deployed.groups.get(group) or {}).items():
            params = params if isinstance(params, dict) else {}
            found.setdefault(str(params.get("cls") or name), params)
    return found


def _unset(value) -> bool:
    return value in (None, "", {}, [])


def _adopt(board, spec, res, place, setups, host_device, configs_dir, hardware) -> Proposal | None:
    tags = (place or {}).get("tags") or {}
    record = spec.get("board_record")
    guess = guess_setup(set(res), tags.get("boot-strategy"), setups, configs_dir)

    fields: dict = {}
    if guess:
        fields["setup"] = guess
    if record is None:
        fields["state"] = "active" if guess else "unmanaged"
    if host_device:
        fields["exporter_host"] = host_device
    # A secret never belongs in NetBox Board fields (and redaction would leave "<redacted>").
    extra = {
        k: v for k, v in tags.items() if k not in _NOT_EXTRA_TAGS and not SECRET_KEY.search(str(k))
    }
    if extra:
        fields["extra_tags"] = extra

    jtag = res.get("XilinxDeviceJTAG") or {}
    tvars = {k: jtag[k] for k in ("root_target", "microblaze_target") if k in jtag}
    tvars = {k: v for k, v in tvars.items() if not SECRET_KEY.search(k)}
    vivado = (res.get("XilinxVivadoTool") or {}).get("vivado_path")
    if vivado and vivado != getattr(hardware, "vivado_path", None):
        tvars["vivado_path"] = vivado
    if tvars:
        fields["template_vars"] = tvars

    kuiper = res.get("KuiperRelease") or {}
    for key, source in (
        ("kuiper_release", "release_version"),
        ("kuiper_bootbin", "BOOTBIN_path"),
        ("kuiper_devicetree", "device_tree_path"),
        ("kuiper_kernel", "kernel_path"),
    ):
        if kuiper.get(source):
            fields[key] = kuiper[source]

    before = {k: (record or {}).get(k) for k in fields}
    if record is not None:
        # Fill gaps only: leave what a person already set in NetBox alone.
        fields = {k: v for k, v in fields.items() if _unset(before[k])}
        before = {k: before[k] for k in fields}
    if not fields:
        return None
    summary = (
        f"Record {board} as a {guess} board in NetBox"
        if guess
        else f"Record {board} in NetBox as unmanaged: no setup matches what the host runs"
    )
    return Proposal(
        board,
        "adopt",
        summary,
        found=dict(fields),
        netbox={k: before[k] for k in fields} if record is not None else {"board": None},
        ops=[{"op": "set_board", "board": board, "fields": fields, "before": before}],
        applicable=True,
    )


# Hand-config resource parameters a Task 9 template variable can carry: (class, param, variable).
_CARRIED = (
    ("XilinxVivadoTool", "vivado_path", "vivado_path"),
    ("XilinxVivadoTool", "xsdb_path", "xsdb_path"),
    ("XilinxVivadoTool", "version", "vivado_version"),
    ("XilinxDeviceJTAG", "root_target", "root_target"),
    ("XilinxDeviceJTAG", "microblaze_target", "microblaze_target"),
    ("TFTPServerResource", "address", "tftp_address"),
    ("TFTPServerResource", "port", "tftp_port"),
    ("TFTPServerResource", "root", "tftp_root"),
)
HA_DELAY_DEFAULT = attr.fields(HomeAssistantOutlet).delay.default  # when the template omits it


def _differs(found, rendered) -> bool:
    return rendered is None or str(found) != str(rendered)


def _fill(board, spec, res, place, hardware, configs_dir) -> Proposal | None:
    """Hand-only values the render would drop, as template vars, a plug delay and a tag.

    Only for a board NetBox does not manage yet: managing it applies the render, so what the
    render lacks must be in NetBox first. Values are the hand config's, as found; a
    secret-keyed key or a redacted value is never proposed.
    """
    record = spec.get("board_record")
    if spec.get("managed", False) or record is None or not spec.get("setup"):
        return None
    try:
        groups = render_spec(spec, hardware, configs_dir)
    except RenderError:
        return None  # nothing to compare with; check 1 reports the render failure
    rendered: dict[str, dict] = {}
    for group in groups.values():
        for name, params in group.items():
            if isinstance(params, dict):
                rendered.setdefault(str(params.get("cls") or name), params)

    def usable(key, value) -> bool:
        return not _unset(value) and not SECRET_KEY.search(key) and value != "<redacted>"

    old_vars = dict(record.get("template_vars") or {})
    new_vars: dict = {}
    for cls, param, var in _CARRIED:
        value = (res.get(cls) or {}).get(param)
        if (
            usable(var, value)
            and _differs(value, (rendered.get(cls) or {}).get(param))
            and old_vars.get(var) != value  # already in NetBox: the template just doesn't emit it
        ):
            new_vars[var] = value

    fields: dict = {}
    before: dict = {}
    ops: list[dict] = []
    found: dict = {}
    note = ""
    if new_vars:
        fields["template_vars"] = {**old_vars, **new_vars}  # set_board replaces the whole dict
        before["template_vars"] = old_vars
        found.update(new_vars)

    place_tag = ((place or {}).get("tags") or {}).get("board-location")
    old = dict(record.get("extra_tags") or {})
    if (
        place_tag
        and place_tag != (spec.get("tags") or {}).get("board-location")
        and old.get("board-location") != place_tag
    ):
        fields["extra_tags"] = {**old, "board-location": place_tag}
        before["extra_tags"] = old
        found["board-location"] = place_tag
    netbox_state: dict = dict(before)
    if fields:
        ops.append({"op": "set_board", "board": board, "fields": fields, "before": before})

    delay = (res.get("HomeAssistantOutlet") or {}).get("delay")
    power = (spec.get("connections") or {}).get("power") or []
    entry = power[0] if power else {}
    settings = entry.get("settings")
    if (
        isinstance(delay, (int, float))
        and not isinstance(delay, bool)
        and isinstance(settings, dict)
        and settings.get("type") == "homeassistant"
        and isinstance(entry.get("device_id"), int)
    ):
        current = (rendered.get("HomeAssistantOutlet") or {}).get("delay", HA_DELAY_DEFAULT)
        try:
            differs = float(current) != float(delay)
        except (TypeError, ValueError):
            differs = True
        if differs and settings.get("delay") != delay:
            ops.append(
                {
                    "op": "set_custom_field",
                    "model": "dcim.device",
                    "id": entry["device_id"],
                    "field": "labgrid_power",
                    "before": dict(settings),
                    "after": {**settings, "delay": delay},
                }
            )
            found["delay"] = delay
            plug = entry.get("device") or entry["device_id"]
            note = (
                f"; delay is set on power device {plug}, it applies to every outlet of that device"
            )
            netbox_state["delay"] = settings.get("delay", "unset")
    if not ops:
        return None
    return Proposal(
        board,
        "fill-template-vars",
        f"Record values only the hand-written config of {board} has ({', '.join(sorted(found))}) "
        f"so that managing the board does not remove them{note}",
        found=found,
        netbox=netbox_state,
        ops=ops,
        applicable=True,
    )


def proposals_for(
    board: str,
    spec: dict | None,
    deployed: DeployedConfig | None,
    groups: list[str],
    place: dict | None,
    setups: list[dict],
    host_device: str,
    exporter_configs_dir: Path,
    hardware: HostHardware | None = None,
) -> list[Proposal]:
    if spec is None:
        return [
            Proposal(
                board,
                "missing-device",
                f"No NetBox device named {board}; onboard it with adi-lg netbox add-hardware",
                found={"board": board},
                netbox={"device": None},
            )
        ]

    res = _resources(deployed, groups)
    tags = (place or {}).get("tags") or {}
    out: list[Proposal] = []
    device_id = spec["device_id"]
    missing = spec.get("missing") or []

    if "board" in missing or "setup" in missing:
        adopt = _adopt(board, spec, res, place, setups, host_device, exporter_configs_dir, hardware)
        if adopt:
            out.append(adopt)

    for field_name, tag, current in (
        ("carrier", "carrier", spec.get("carrier")),
        ("daughter_board", "daughter-board", spec.get("chip")),
        ("runner_label", "runner", (spec.get("tags") or {}).get("runner")),
    ):
        value = tags.get(tag)
        if value and _unset(current):
            out.append(
                Proposal(
                    board,
                    "set-field",
                    f"Set {field_name} on {board} to {value}",
                    found={field_name: value},
                    netbox={field_name: None},
                    ops=[
                        {
                            "op": "set_custom_field",
                            "model": "dcim.device",
                            "id": device_id,
                            "field": field_name,
                            "before": None,
                            "after": value,
                        }
                    ],
                    applicable=True,
                )
            )

    conns = spec.get("connections") or {}
    uart = conns.get("uart")
    port = (res.get("RawSerialPort") or {}).get("port")
    if uart and uart.get("port_id") is not None and port and port != uart.get("serial_path"):
        out.append(
            Proposal(
                board,
                "set-serial-path",
                f"Set labgrid_serial_path on {uart.get('device')} / {uart.get('port')} "
                "to the port the host exports",
                found={"serial_path": port},
                netbox={"serial_path": uart.get("serial_path")},
                ops=[
                    {
                        "op": "set_custom_field",
                        "model": "dcim.consoleserverport",
                        "id": uart["port_id"],
                        "field": "labgrid_serial_path",
                        "before": uart.get("serial_path"),
                        "after": port,
                    }
                ],
                applicable=True,
            )
        )

    address = (res.get("NetworkService") or {}).get("address")
    if isinstance(address, str):
        try:
            ip = ipaddress.ip_address(address.strip())
        except ValueError:
            ip = None  # a hostname: NetBox needs an address
        if ip is not None and ip.version != 4:
            ip = None  # apply compares primary_ip4 against a v4 `before`
        target = spec.get("target_ip")
        if ip is not None and str(ip) != target:
            out.append(
                Proposal(
                    board,
                    "set-ip",
                    f"Set the primary IP of {board} to {ip}",
                    found={"target_ip": str(ip)},
                    netbox={"target_ip": target},
                    ops=[
                        {
                            "op": "set_primary_ip",
                            "id": device_id,
                            "before": target,
                            "after": f"{ip}/{DEFAULT_PREFIX}",
                        }
                    ],
                    applicable=True,
                )
            )

    mux = res.get("USBSDMuxDevice")
    if mux is not None and not conns.get("sd"):
        path = mux.get("control_path")
        out.append(
            Proposal(
                board,
                "missing-connection",
                f"Exporter config uses an SD mux ({path}) but NetBox has no SD connection for {board}",
                found={"kind": "sd", "control_path": path},
                netbox={"sd": None},
            )
        )
    jtag = res.get("XilinxDeviceJTAG")
    if jtag is not None and not conns.get("jtag"):
        where = deployed.path if deployed else "the exporter config"
        out.append(
            Proposal(
                board,
                "missing-connection",
                f"Exporter config {where} uses a JTAG cable but NetBox has no JTAG connection for {board}",
                found={"kind": "jtag", "root_target": jtag.get("root_target")},
                netbox={"jtag": None},
            )
        )
    fill = _fill(board, spec, res, place, hardware, exporter_configs_dir)
    if fill:
        out.append(fill)
    return out
