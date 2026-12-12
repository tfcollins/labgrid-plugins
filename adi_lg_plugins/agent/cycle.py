"""One report-only agent cycle: scan this host, compare with NetBox, post a report.

Read-only on the host: the probe never opens a serial device, and nothing is written
here (no cache files). The coordinator is only read, through its open GET endpoints.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import socket
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from adi_lg_plugins.agent import checks
from adi_lg_plugins.agent.clients import NetBoxAgentClient, NetBoxError, NetBoxUnavailable
from adi_lg_plugins.agent.deployed import DeployedConfig, config_for_place, find_deployed
from adi_lg_plugins.agent.propose import proposals_for
from adi_lg_plugins.agent.redact import redact
from adi_lg_plugins.agent.render import RenderError, expected_tags, render_spec  # noqa: F401
from adi_lg_plugins.hw_ci import coordinator
from adi_lg_plugins.tools.netbox import provision
from adi_lg_plugins.tools.netbox.discover import HostHardware, discover_local

log = logging.getLogger(__name__)


@dataclass
class AgentConfig:
    netbox_url: str
    netbox_token: str
    coordinator: str
    host: str
    host_device: str
    exporter_configs_dir: Path
    root: str = ""

    @classmethod
    def from_env(cls) -> AgentConfig:
        env = os.environ
        missing = [k for k in ("NETBOX_URL", "NETBOX_TOKEN", "LG_COORDINATOR") if not env.get(k)]
        if missing:
            raise SystemExit(f"missing environment: {', '.join(missing)}")
        host = env.get("AGENT_HOST") or socket.gethostname().split(".")[0]
        configs = env.get("LG_EXPORTER_CONFIGS")
        return cls(
            netbox_url=env["NETBOX_URL"],
            netbox_token=env["NETBOX_TOKEN"],
            coordinator=env["LG_COORDINATOR"],
            host=host,
            host_device=env.get("AGENT_HOST_DEVICE") or host,
            exporter_configs_dir=Path(configs)
            if configs
            else provision.find_exporter_configs_dir(),
        )


def make_client(cfg: AgentConfig) -> NetBoxAgentClient:
    return NetBoxAgentClient(cfg.netbox_url, cfg.netbox_token)


def _version() -> str:
    try:
        return metadata.version("labgrid-plugins")
    except metadata.PackageNotFoundError:
        return "0.0.0"


def _coordinator_read(name: str, fn, api: str):
    try:
        return fn(api)
    except Exception as e:  # noqa: BLE001 - any failure just makes the coordinator-side items unknown
        log.warning(
            "coordinator %s unavailable (%s): those checks are unknown", name, type(e).__name__
        )
        return None


def _unknown(board: str, message: str) -> list[dict]:
    item = [{"kind": "netbox", "item": "agent", "status": "unknown", "message": message}]
    return [
        {"board": board, "level": level, "status": "unknown", "items": [dict(i) for i in item]}
        for level in (1, 2)
    ]


def _error_message(e: Exception) -> str:
    """Type name, plus the text only for errors whose messages are ours and never quote content."""
    if isinstance(e, (RenderError, NetBoxError)):
        return f"{type(e).__name__}: {str(e)[:200]}"
    return type(e).__name__


def _select_boards(places, deployed, client, host_device):
    """{board name: (deployed config, groups, place)}: places served from this host, plus NetBox's."""
    boards: dict[str, tuple[DeployedConfig | None, list[str], dict | None]] = {}
    for place in places or []:
        found = config_for_place(place, deployed)
        if found:
            boards[place["name"]] = (found[0], found[1], place)
    by_name = {p["name"]: p for p in places or []}
    for name in client.boards_for_host(host_device):
        if name not in boards:
            place = by_name.get(name)
            found = config_for_place(place, deployed) if place else None
            boards[name] = (found[0], found[1], place) if found else (None, [], place)
    return boards


def _check_board(
    name,
    cfg,
    client,
    setups,
    hardware,
    deployed_cfg,
    groups,
    place,
    resources,
    catalog,
    places_known,
):
    spec = client.spec(name)
    own_hw = hardware.without(deployed_cfg.path) if deployed_cfg else hardware
    if spec is None:
        outcomes = _unknown(name, f"NetBox has no device named {name}")
    else:
        try:
            rendered = render_spec(spec, hardware, cfg.exporter_configs_dir)
        except RenderError:
            rendered = None
        level1 = checks.check_records(
            spec, rendered, deployed_cfg, groups, place, catalog, places_known=places_known
        )
        level2 = checks.check_hardware(
            spec, hardware, resources, deployed_cfg.exporter if deployed_cfg else None, groups
        )
        outcomes = [checks.outcome_payload(name, o) for o in (level1, level2)]
    props = proposals_for(
        name, spec, deployed_cfg, groups, place, setups, cfg.host_device,
        cfg.exporter_configs_dir, own_hw,
    )  # fmt: skip
    return outcomes, [p.payload() for p in props]


def run_once(cfg: AgentConfig, *, dry_run: bool = False) -> dict:
    """Scan, compare, and (unless ``dry_run``) post one report. Returns the report.

    Raises :class:`NetBoxUnavailable` before posting if NetBox is down.
    """
    client = make_client(cfg)
    hardware: HostHardware = discover_local(cfg.root)
    deployed = find_deployed(cfg.root, hostname=cfg.host)

    places = _coordinator_read("places", coordinator.list_places, cfg.coordinator)
    resources = catalog = None
    if places is not None:  # the coordinator is down otherwise: don't wait on it twice more
        resources = _coordinator_read("resources", coordinator.list_resources, cfg.coordinator)
        catalog = _coordinator_read("catalog", coordinator.get_catalog, cfg.coordinator)
    if places is None:
        log.warning("no places from the coordinator: boards come from NetBox's board list only")

    setups = client.setups()
    boards = _select_boards(places, deployed, client, cfg.host_device)

    check_list: list[dict] = []
    proposal_list: list[dict] = []
    for name in sorted(boards):
        deployed_cfg, groups, place = boards[name]
        try:
            outcomes, props = _check_board(
                name, cfg, client, setups, hardware, deployed_cfg, groups, place,
                resources, catalog, places is not None,
            )  # fmt: skip
        except NetBoxUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 - one bad board must not stop the others
            log.warning("board %s: %s", name, type(e).__name__)
            outcomes, props = _unknown(name, _error_message(e)), []
        check_list += outcomes
        proposal_list += props

    report = redact(
        {
            "report_version": 1,
            "host": cfg.host,
            "agent_version": _version(),
            "hardware": dataclasses.asdict(hardware),
            "configs": [
                {"path": d.path, "exporter": d.exporter, "groups": list(d.groups)} for d in deployed
            ],
            "checks": check_list,
            "proposals": proposal_list,
        }
    )
    if not dry_run:
        client.report(report)
    return report
