"""One agent cycle: scan this host, compare with NetBox, apply managed boards, post a report.

The scan and checks are read-only on the host (the probe never opens a serial device). The
apply step (:func:`_apply_step`) then changes the host and the coordinator only for boards
NetBox marks ``managed`` whose exporter host is this host, and for boards the agent's state
file holds whose spec now says ``managed: false`` (Stop managing). It needs the coordinator
login ``LG_COORDINATOR_USER``/``LG_COORDINATOR_PASSWORD``; without it, or with NetBox or the
coordinator unreachable, nothing is applied and every managed board is reported ``pending``.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import logging
import os
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from importlib import metadata
from pathlib import Path

import yaml

from adi_lg_plugins.agent import apply, checks
from adi_lg_plugins.agent.apply import (
    FAILED,
    IN_SYNC,
    NOT_MANAGED,
    PENDING,
    AgentState,
    ApplyResult,
)
from adi_lg_plugins.agent.clients import NetBoxAgentClient, NetBoxError, NetBoxUnavailable
from adi_lg_plugins.agent.deployed import (
    GENERATED_DIR,
    DeployedConfig,
    config_for_place,
    find_deployed,
    selectable,
)
from adi_lg_plugins.agent.hostops import RestCoordinatorOps, SystemHostOps
from adi_lg_plugins.agent.propose import proposals_for
from adi_lg_plugins.agent.redact import redact
from adi_lg_plugins.agent.render import RenderError, render_spec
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
    # Exporter name of a unit without -n: labgrid's default, the unshortened hostname
    # (``host`` above stays short). None means socket.gethostname() at run time.
    exporter_hostname: str | None = None
    # The agents' coordinator user, for the apply step's acquire/match/tag writes. Optional:
    # without it nothing is applied. The password never appears in a repr, log or report.
    coordinator_user: str | None = None
    coordinator_password: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> AgentConfig:
        env = os.environ
        missing = [k for k in ("NETBOX_URL", "NETBOX_TOKEN", "LG_COORDINATOR") if not env.get(k)]
        if missing:
            raise SystemExit(f"missing environment: {', '.join(missing)}")
        # LG_COORDINATOR is the gRPC address (as for the exporter); the REST API base is
        # derived from it (host:8000) unless ADI_LG_API / LG_API is set.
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
            coordinator_user=env.get("LG_COORDINATOR_USER") or None,
            coordinator_password=env.get("LG_COORDINATOR_PASSWORD") or None,
        )


def make_client(cfg: AgentConfig) -> NetBoxAgentClient:
    return NetBoxAgentClient(cfg.netbox_url, cfg.netbox_token)


def make_host_ops(cfg: AgentConfig) -> SystemHostOps:
    return SystemHostOps(cfg.root)


def make_coord_ops(cfg: AgentConfig, api: str, cookie: str, fresh) -> RestCoordinatorOps:
    return RestCoordinatorOps(api, cookie, fresh=fresh)


def make_is_active(cfg: AgentConfig, host):
    """How ``find_deployed`` asks whether a unit runs; None is its default (systemctl)."""
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _version() -> str:
    try:
        return metadata.version("labgrid-plugins")
    except metadata.PackageNotFoundError:
        return "0.0.0"


COORDINATOR_DOWN = "coordinator unreachable; records not compared"


@dataclass
class CycleResult:
    report: dict
    response: dict | None = None  # NetBox's ingest answer; None on a dry run
    errors: list[str] = dataclasses.field(default_factory=list)  # each one exits 2 in the CLI


def _coordinator_read(name: str, fn, api: str):
    try:
        return fn(api)
    except Exception as e:  # noqa: BLE001 - any failure just makes the coordinator-side items unknown
        log.warning(
            "coordinator %s unavailable (%s): those checks are unknown", name, type(e).__name__
        )
        return None


def _unknown(board: str, message: str, kind: str = "netbox", item: str = "agent") -> list[dict]:
    one = {"kind": kind, "item": item, "status": "unknown", "message": message}
    return [
        {"board": board, "level": level, "status": "unknown", "items": [dict(one)]}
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
    spec,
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
    own_hw = hardware.without(deployed_cfg.path) if deployed_cfg else hardware
    if spec is None:
        outcomes = _unknown(name, f"NetBox has no device named {name}")
    else:
        render_error = None
        try:
            rendered = render_spec(spec, hardware, cfg.exporter_configs_dir)
        except Exception as e:  # noqa: BLE001 - the type only: a message may quote the spec
            rendered, render_error = None, type(e).__name__
        exporter = deployed_cfg.exporter if deployed_cfg else None
        if (
            spec.get("managed")
            and deployed_cfg
            and deployed_cfg.path == f"{apply.LABGRID_DIR}/{name}.yaml"
        ):
            exporter = apply.exporter_name(name)  # the agent's own exporter
        level1 = checks.check_records(
            spec, rendered, deployed_cfg, groups, place, catalog,
            places_known=places_known, render_error=render_error, exporter=exporter,
        )  # fmt: skip
        level2 = checks.check_hardware(
            spec, hardware, resources, deployed_cfg.exporter if deployed_cfg else None, groups
        )
        outcomes = [checks.outcome_payload(name, o) for o in (level1, level2)]
    props = proposals_for(
        name, spec, deployed_cfg, groups, place, setups, cfg.host_device,
        cfg.exporter_configs_dir, own_hw,
    )  # fmt: skip
    return outcomes, [p.payload() for p in props]


def _log_response(response) -> None:
    if not isinstance(response, dict):
        return
    errors = response.get("errors") or []
    skipped = response.get("skipped") or 0
    if errors or skipped:
        first = str(errors[0])[:200] if errors else "-"
        log.warning(
            "NetBox rejected part of the report: %d errors (first: %s), %d checks skipped",
            len(errors),
            first,
            skipped,
        )


RECHECK_COORDINATOR_DOWN = "coordinator unreachable after this run's apply"


@dataclass
class _Scan:
    """This host's exporter configs and the coordinator's view of them, at one moment."""

    deployed: list[DeployedConfig]
    usable: list[DeployedConfig]
    places: list[dict] | None
    resources: list | None
    catalog: dict | None
    boards: dict


def _scan(cfg: AgentConfig, host, api: str, client, unit_problems: list[str]) -> _Scan:
    deployed = find_deployed(
        cfg.root,
        hostname=cfg.exporter_hostname,
        is_active=make_is_active(cfg, host),
        problems=unit_problems,
    )
    usable = selectable(deployed)
    places = _coordinator_read("places", coordinator.list_places, api)
    resources = catalog = None
    if places is not None:  # the coordinator is down otherwise: don't wait on it twice more
        resources = _coordinator_read("resources", coordinator.list_resources, api)
        catalog = _coordinator_read("catalog", coordinator.get_catalog, api)
    boards = _select_boards(places, usable, client, cfg.host_device)
    return _Scan(deployed, usable, places, resources, catalog, boards)


def _compare(cfg, client, setups, hardware, scan: _Scan, specs: dict):
    """(checks, proposals, spec fetches NetBox answered "unavailable") for the scan's boards.

    Fetches only the specs ``specs`` lacks, and stores them there for the apply step.
    """
    check_list: list[dict] = []
    proposal_list: list[dict] = []
    unavailable = 0
    for name in sorted(scan.boards):
        deployed_cfg, groups, place = scan.boards[name]
        try:
            if name not in specs:
                specs[name] = client.spec(name)
            outcomes, props = _check_board(
                name, specs[name], cfg, client, setups, hardware, deployed_cfg, groups, place,
                scan.resources, scan.catalog, True,
            )  # fmt: skip
        except Exception as e:  # noqa: BLE001 - one bad board must not stop the others
            if isinstance(e, NetBoxUnavailable):
                unavailable += 1
            log.warning("board %s: %s", name, type(e).__name__)
            outcomes, props = _unknown(name, _error_message(e)), []
        check_list += outcomes
        proposal_list += props
    return check_list, proposal_list, unavailable


def _state_boards(cfg: AgentConfig) -> dict | None:
    """The state file's boards, or None when it can't be read."""
    try:
        return copy.deepcopy(AgentState.load(_state_path(cfg)).boards)
    except Exception:  # noqa: BLE001 - the apply step reports an unreadable state itself
        return None


def _touched(before: dict | None, after: dict | None) -> set[str]:
    """Boards whose entry in the state file this run's apply step changed."""
    if before is None or after is None:
        return set()
    return {n for n in set(before) | set(after) if before.get(n) != after.get(n)}


def run_cycle(cfg: AgentConfig, *, dry_run: bool = False) -> CycleResult:
    """Scan, compare, and (unless ``dry_run``) post one report.

    Raises :class:`NetBoxUnavailable` before posting if NetBox is down: when ``setups()``
    or ``boards_for_host()`` fail, or every board's spec fetch does. One board's failed
    fetch only makes that board ``unknown``.
    """
    client = make_client(cfg)
    hardware: HostHardware = discover_local(cfg.root)
    host = make_host_ops(cfg)
    api = coordinator._resolve_api(cfg.coordinator)  # LG_COORDINATOR is the gRPC address
    unit_problems: list[str] = []
    scan = _scan(cfg, host, api, client, unit_problems)
    deployed, usable, places = scan.deployed, scan.usable, scan.places
    boards = scan.boards
    errors: list[str] = []
    setups = client.setups()

    # An exporter unit whose name or config is unknown (e.g. an EnvironmentFile this user
    # can't read): its places can't be matched, so say so rather than report 0 boards.
    errors += sorted(set(unit_problems))

    check_list: list[dict] = []
    proposal_list: list[dict] = []
    specs: dict[str, dict | None] = {}  # fetched specs, for the apply step
    netbox_down = False  # a spec fetch answered "unavailable": nothing is applied
    if places is None:
        # Without places nothing can be compared; no proposals either, so NetBox keeps the
        # open ones (it leaves a board's proposals alone when all its checks are unknown).
        errors.append(f"coordinator unreachable at {api}: {len(boards)} boards not compared")
        for name in sorted(boards):
            check_list += _unknown(name, COORDINATOR_DOWN, kind="coordinator", item="places")
            try:  # only to say which managed boards wait
                specs[name] = client.spec(name)
            except Exception as e:  # noqa: BLE001 - type name only
                log.warning("board %s: %s", name, type(e).__name__)
    else:
        if not boards and any(d.exporter for d in deployed):
            errors.append("this host runs exporter configs but no coordinator place matches them")
        check_list, proposal_list, unavailable = _compare(
            cfg, client, setups, hardware, scan, specs
        )
        netbox_down = unavailable > 0
        if boards and unavailable == len(boards):
            raise NetBoxUnavailable("every board spec fetch failed")

    # this run's own check 1 per board: a switch only starts from a clean check
    level1 = {c["board"]: c["status"] for c in check_list if c.get("level") == 1}
    before = None if dry_run else _state_boards(cfg)
    applies, apply_errors = _apply_step(
        cfg,
        boards=boards,
        level1=level1,
        specs=specs,
        netbox_down=netbox_down,
        places=places,
        deployed=deployed,
        usable=usable,
        hardware=hardware,
        host=host,
        api=api,
        dry_run=dry_run,
    )
    errors += apply_errors

    touched = _touched(before, None if dry_run else _state_boards(cfg))
    if touched:
        # The scan above is from before the apply: reported as is, its checks and proposals
        # would ask NetBox to undo what was just applied (a set-ip back to the old address).
        # Compare again from the host and coordinator as they are now.
        rescan = _scan(cfg, host, api, client, [])
        if rescan.places is None:
            log.warning("re-check after apply: coordinator unavailable; %s unknown", touched)
            check_list = [c for c in check_list if c["board"] not in touched]
            proposal_list = [p for p in proposal_list if p.get("board") not in touched]
            for name in sorted(touched):
                check_list += _unknown(name, RECHECK_COORDINATOR_DOWN, "coordinator", "places")
        else:
            deployed = rescan.deployed
            check_list, proposal_list, _ = _compare(cfg, client, setups, hardware, rescan, specs)

    report = redact(
        {
            "report_version": 2,
            "host": cfg.host,
            # AGENT_HOST_DEVICE: the NetBox device this host is. It selects the boards above, so
            # NetBox must attribute this report's applies (and the scan) to the same device;
            # ``host`` stays the short host name the scan and proposals are kept under.
            "host_device": cfg.host_device,
            "agent_version": _version(),
            "hardware": dataclasses.asdict(hardware),
            "configs": [
                {"path": d.path, "exporter": d.exporter, "groups": list(d.groups)} for d in deployed
            ],
            "checks": check_list,
            "proposals": proposal_list,
            "applies": applies,
        }
    )
    response = None
    if not dry_run:
        answer = client.report(report)
        response = answer if isinstance(answer, dict) else {}
        _log_response(response)
    return CycleResult(report, response, errors)


def run_once(cfg: AgentConfig, *, dry_run: bool = False) -> dict:
    """:func:`run_cycle`, returning only the report."""
    return run_cycle(cfg, dry_run=dry_run).report


# --- the apply step ---------------------------------------------------------------------------

APPLY_COORDINATOR_DOWN = "coordinator unreachable; nothing applied"
APPLY_NETBOX_DOWN = "NetBox unreachable; nothing applied"
LOGIN_FAILED = "coordinator login failed"


def _state_path(cfg: AgentConfig) -> Path:
    return Path(cfg.root + str(apply.STATE_PATH))


def render_body(spec: dict, hardware, configs_dir: Path) -> str:
    """The generated file's body: the unredacted render as YAML (what the hash covers)."""
    groups = render_spec(spec, hardware, configs_dir, redact=False)
    return yaml.safe_dump(groups, sort_keys=False)


def _generated(cfg: DeployedConfig | None) -> bool:
    return cfg is not None and os.path.dirname(cfg.path) == GENERATED_DIR


@dataclass
class _Plan:
    action: str  # "apply", "switch", "revert", or "done" (``result`` says why)
    body: str = ""
    hand: DeployedConfig | None = None
    hand_groups: list[str] = field(default_factory=list)
    hand_path: str = ""
    hand_unit: str = ""
    places_on_hand: list[str] = field(default_factory=list)
    result: ApplyResult | None = None


def _places_on(path: str, places: list[dict], usable: list[DeployedConfig]) -> list[str]:
    """The places whose matches point at the config ``path``."""
    out = []
    for p in places:
        found = config_for_place(p, usable)
        if found and found[0].path == path:
            out.append(p["name"])
    return out


def _saved_hand(name: str, host, deployed: list[DeployedConfig], state: AgentState):
    """(hand path, hand unit) a switched board came from; ("", "") without a saved hand
    config (a wizard board); None when it has one but its hand file can't be found."""
    entry = state.boards.get(name) or {}
    if entry.get("hand_path") and entry.get("hand_unit"):
        return entry["hand_path"], entry["hand_unit"]
    text = host.read(apply.handmade_path(name))
    if text is None:
        return "", ""
    exporters = {p.split("/")[0] for p in apply._saved_patterns(text)}
    found = [
        d
        for d in deployed
        if d.unit and not d.user_unit and not _generated(d) and d.exporter
        if any(fnmatchcase(d.exporter, e) for e in exporters)
    ]
    found.sort(key=lambda d: d.active is not True)
    return (found[0].path, found[0].unit) if found else None


PLACE_ELSEWHERE = "place points at an exporter this host does not run"
CHECK1_NOT_PASS = "check 1 does not pass yet"
REVERT_RETRY = "Stop managing failed; to retry, press Manage, then Stop managing"


def _place_free_for_apply(name: str, place: dict | None) -> bool:
    """Whether a fresh apply cannot take the board from another exporter: the place is missing,
    has no match, or already points only at ``dut-<board>``."""
    exporters = {p.split("/")[0] for p in apply._patterns(place)}
    return not exporters or exporters == {apply.exporter_name(name)}


def _plan(
    name, spec, *, cfg, boards, places, deployed, usable, hardware, host, state, dry_run,
    level1=None,
):  # fmt: skip
    """What to do for one board (R16). Reads the host; changes only the state file (R15, R26)."""
    deployed_cfg, groups, place = boards[name]
    if not spec.get("managed"):
        if state.revert_failed(name) is not None:
            # R26: a failed Stop managing is not retried every run; Manage then Stop managing
            reason = state.revert_reason(name)
            message = f"{REVERT_RETRY} ({reason})" if reason else REVERT_RETRY
            running = state.applied(name) or ""
            return _Plan("done", result=ApplyResult(name, FAILED, message, running))
        hand = _saved_hand(name, host, deployed, state)
        if hand is None:
            running = state.applied(name) or ""
            return _Plan(
                "done", result=ApplyResult(name, FAILED, "hand file is not known", running)
            )
        path, unit = hand
        return _Plan(
            "revert",
            hand_path=path,
            hand_unit=unit,
            places_on_hand=_places_on(path, places, usable) if path else [],
        )
    if state.clear_revert_failed(name):
        # R26: managed again after a failed Stop managing; a later Stop managing retries it
        log.info("apply %s: managed again; the failed Stop managing is cleared", name)
        if not dry_run:
            state.save()
    try:
        body = render_body(spec, hardware, cfg.exporter_configs_dir)
    except Exception as e:  # noqa: BLE001 - the type only: a message may quote the spec
        running = state.applied(name) or ""
        message = f"the board spec could not be rendered ({type(e).__name__})"
        return _Plan("done", result=ApplyResult(name, FAILED, message, running))
    hand = None if _generated(deployed_cfg) else deployed_cfg
    if not state.switched(name) and hand is None and host.read(apply.handmade_path(name)):
        # R15: an earlier switch saved the hand group and got past the hand-file edit
        log.warning("apply %s: an earlier switch got past the hand file; continuing", name)
        state.mark_switched(name)
        if not dry_run:
            state.save()
    if state.switched(name) or hand is None:
        if hand is None and name not in state.boards and not _place_free_for_apply(name, place):
            # the place's match names an exporter none of this host's configs can be tied to:
            # applying would start a second exporter for the board, with nothing saved to undo
            running = state.applied(name) or ""
            return _Plan("done", result=ApplyResult(name, FAILED, PLACE_ELSEWHERE, running))
        return _Plan("apply", body=body)
    if (level1 or {}).get(name) != "pass":
        # the switch must change nothing the board exports: only from this run's clean check 1
        running = state.applied(name) or ""
        return _Plan("done", result=ApplyResult(name, PENDING, CHECK1_NOT_PASS, running))
    return _Plan(
        "switch",
        body=body,
        hand=hand,
        hand_groups=list(groups),
        places_on_hand=_places_on(hand.path, places, usable),
    )


def _dry_result(name: str, plan: _Plan, state: AgentState, host) -> ApplyResult:
    running = state.applied(name) or ""
    if plan.action == "apply":
        if apply.in_sync(name, plan.body, state=state, host=host):
            return ApplyResult(name, IN_SYNC, "", running)
        return ApplyResult(name, PENDING, "dry run: would apply", running)
    if plan.action == "switch":
        return ApplyResult(name, PENDING, "dry run: would switch", running)
    return ApplyResult(name, PENDING, "dry run: would stop managing", running)


def _execute(name, spec, plan: _Plan, *, state, host, coord, now) -> ApplyResult:
    if plan.action == "apply":
        return apply.apply_board(
            name, spec, plan.body, state=state, host=host, coord=coord, now=now
        )
    if plan.action == "switch":
        result = apply.switch_board(
            name, spec, plan.body,
            hand=plan.hand, hand_groups=plan.hand_groups, places_on_hand=plan.places_on_hand,
            state=state, host=host, coord=coord, now=now,
        )  # fmt: skip
        if result.status == IN_SYNC and state.switched(name):
            # Stop managing finds its way back even once the hand file no longer names it
            state.boards[name].update(hand_path=plan.hand.path, hand_unit=plan.hand.unit)
            state.save()
        return result
    return apply.revert_board(
        name,
        hand_path=plan.hand_path,
        hand_unit=plan.hand_unit,
        original_match=None,
        places_on_hand=plan.places_on_hand,
        state=state,
        host=host,
        coord=coord,
        now=now,
    )


def _login(cfg: AgentConfig, api: str) -> str | None:
    if not cfg.coordinator_user or not cfg.coordinator_password:
        log.warning("%s: no coordinator user configured", LOGIN_FAILED)
        return None
    try:
        return coordinator.login(api, cfg.coordinator_user, cfg.coordinator_password)
    except Exception as e:  # noqa: BLE001 - type name only: the text may quote the request
        log.warning("%s (%s)", LOGIN_FAILED, type(e).__name__)
        return None


def _release_stale_holds(cfg, coord, places, ours: set[str]) -> None:
    """R8: release places of this host that the agent's own user holds (a crashed run).

    One agent runs per host (a oneshot timer), so this never releases a live run's hold.
    Only this host's places: the agents' coordinator user may be shared between hosts.
    """
    for p in places:
        if p.get("name") not in ours or not p.get("acquired"):
            continue
        if p.get("acquired_username") != cfg.coordinator_user:
            continue
        try:
            coord.release(p["name"])
            log.warning("released %s: held by this agent's user from an earlier run", p["name"])
        except Exception as e:  # noqa: BLE001 - type name only
            log.warning("releasing %s failed (%s)", p["name"], type(e).__name__)


# netbox-dut's BOARD_NAME_RE (netbox_dut/onboard/rules.py), matched whole. A name becomes a
# file name, a systemd instance name, an exporter name and a place URL segment, so anything
# else (glob characters, slashes, spaces) is never acted on.
BOARD_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# Suffixes of the agent's own files in /var/lib/labgrid: a board named ``x.handmade`` would
# overwrite board x's saved hand config.
RESERVED_SUFFIXES = (".handmade", ".prev", ".stopped", ".failed", ".reverted", ".yaml", ".lock")
BAD_NAME = "board name is not usable"
STATE_UNREADABLE = "agent state unreadable"
LOCK_BUSY = "another agent run is applying"
APPLY_DIR_UNUSABLE = "apply directory unusable"


def usable_board_name(name: str) -> bool:
    return bool(BOARD_NAME_RE.fullmatch(name or "")) and not name.endswith(RESERVED_SUFFIXES)


def _apply_step(
    cfg, *, boards, specs, netbox_down, places, deployed, usable, hardware, host, api, dry_run,
    level1=None,
) -> tuple[list[dict], list[str]]:  # fmt: skip
    """Apply, switch or stop managing this host's boards; returns (report ``applies``, errors).

    Never raises: a board whose step fails is reported, the others go on. Outside a dry run the
    whole step holds ``/var/lib/labgrid/agent.lock``, so a manual ``adi-lg agent once`` during
    a timer run neither applies twice nor releases the other run's holds (R8).
    """
    now = _now()
    ours: dict[str, dict] = {}
    refused: list[dict] = []
    for name in sorted(boards):
        spec = specs.get(name)
        if not isinstance(spec, dict) or spec.get("exporter_host") != cfg.host_device:
            continue  # unknown (a failed fetch is not "managed: false") or another host's
        if not usable_board_name(name):
            if spec.get("managed"):
                log.warning("apply: a managed board's name is not usable; skipped")
                refused.append(ApplyResult(name, FAILED, BAD_NAME, "").payload(now))
            continue
        ours[name] = spec

    def managed_pending(message: str) -> list[dict]:
        return refused + [
            ApplyResult(n, PENDING, message, "").payload(now)
            for n, s in ours.items()
            if s.get("managed")
        ]

    try:
        state = AgentState.load(_state_path(cfg))
    except Exception as e:  # noqa: BLE001 - corrupt or unreadable: report, never crash the run
        log.warning("%s (%s)", STATE_UNREADABLE, type(e).__name__)
        pending = managed_pending(STATE_UNREADABLE)
        errors = [f"{STATE_UNREADABLE} ({type(e).__name__}): nothing applied"] if ours else []
        return pending, errors
    work = {n: s for n, s in ours.items() if s.get("managed") or n in state.boards}
    if not work:
        return refused, []

    def everyone(message: str) -> list[dict]:
        return refused + [
            ApplyResult(n, PENDING, message, state.applied(n) or "").payload(now)
            for n, s in work.items()
            if s.get("managed")
        ]

    # nothing below changes the host or the coordinator until the lock is held
    if places is None:
        return everyone(APPLY_COORDINATOR_DOWN), []
    if netbox_down:
        return everyone(APPLY_NETBOX_DOWN), []
    if dry_run:
        applies, errors = _apply_boards(
            cfg, state, ours, boards=boards, places=places, deployed=deployed, usable=usable,
            hardware=hardware, host=host, api=api, cookie=None, now=now, level1=level1,
        )  # fmt: skip
        return refused + applies, errors
    cookie = _login(cfg, api)
    if cookie is None:
        return everyone(LOGIN_FAILED), [f"{LOGIN_FAILED}: {len(work)} boards not applied"]
    with contextlib.ExitStack() as stack:
        try:  # only taking the lock: errors of the step itself are not this
            locked = stack.enter_context(host.apply_lock())
        except OSError as e:  # /var/lib/labgrid missing or not writable: report, never crash
            log.warning("%s (%s)", APPLY_DIR_UNUSABLE, type(e).__name__)
            return everyone(APPLY_DIR_UNUSABLE), [
                f"{APPLY_DIR_UNUSABLE} ({type(e).__name__}): nothing applied"
            ]
        if not locked:
            log.warning("%s; nothing applied", LOCK_BUSY)
            return managed_pending(LOCK_BUSY), []
        try:  # again under the lock: the run that held it may have changed it
            state = AgentState.load(_state_path(cfg))
        except Exception as e:  # noqa: BLE001 - type name only
            log.warning("%s (%s)", STATE_UNREADABLE, type(e).__name__)
            return managed_pending(STATE_UNREADABLE), [
                f"{STATE_UNREADABLE} ({type(e).__name__}): nothing applied"
            ]
        applies, errors = _apply_boards(
            cfg, state, ours, boards=boards, places=places, deployed=deployed, usable=usable,
            hardware=hardware, host=host, api=api, cookie=cookie, now=now, level1=level1,
        )  # fmt: skip
        return refused + applies, errors


def _apply_boards(
    cfg, state, ours, *, boards, places, deployed, usable, hardware, host, api, cookie, now,
    level1=None,
) -> tuple[list[dict], list[str]]:  # fmt: skip
    """Plan and run each board; a dry run (``cookie`` None) only says what it would do.

    Called with the state loaded and, outside a dry run, the apply lock held.
    """
    dry_run = cookie is None
    work = {n: s for n, s in ours.items() if s.get("managed") or n in state.boards}
    coord = None
    if not dry_run:
        units = {d.exporter: d.unit for d in deployed if d.exporter and d.unit and not d.user_unit}
        units.update({apply.exporter_name(n): apply.unit_name(n) for n in work})

        def fresh(exporter: str) -> bool:
            return all(
                host.active_since_restart(u) for e, u in units.items() if fnmatchcase(e, exporter)
            )

        coord = make_coord_ops(cfg, api, cookie, fresh)
        here = set(work) | {p["name"] for p in places if config_for_place(p, deployed)}
        _release_stale_holds(cfg, coord, places, here)

    applies: list[dict] = []
    for name, spec in work.items():
        try:
            plan = _plan(
                name, spec, cfg=cfg, boards=boards, places=places, deployed=deployed,
                usable=usable, hardware=hardware, host=host, state=state, dry_run=dry_run,
                level1=level1,
            )  # fmt: skip
            if plan.action == "done":
                result = plan.result
            elif dry_run:
                result = _dry_result(name, plan, state, host)
            else:
                result = _execute(name, spec, plan, state=state, host=host, coord=coord, now=now)
            if not spec.get("managed") and not dry_run and name in state.boards:
                if result.status == NOT_MANAGED:
                    # R7: reverted (or nothing to revert); a later Manage starts clean
                    state.forget(name)
                    state.save()
                elif result.status == FAILED and state.revert_failed(name) is None:
                    # R26: keep the board (it may still run on dut-<board>) and do not retry
                    # every run; Manage clears the mark, Stop managing then tries again
                    state.record_revert_failed(name, result.message)
                    state.save()
        except Exception as e:  # noqa: BLE001 - one board must not stop the others; type only
            log.warning("apply %s: %s", name, type(e).__name__)
            result = ApplyResult(
                name, PENDING, f"apply step raised {type(e).__name__}", state.applied(name) or ""
            )
        log.debug("apply %s: %s", name, result.status)
        applies.append(result.payload(now))
    return applies, []
