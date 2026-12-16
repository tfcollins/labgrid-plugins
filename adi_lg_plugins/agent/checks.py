"""Check 1 (NetBox, the coordinator and the host agree) and check 2 (the hardware is present).

Pure: every input is passed in. Messages never contain secret values or whole resource
dicts; a resource difference names the class and the differing parameter keys only.
"""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass

import attr
from labgrid.factory import target_factory

import adi_lg_plugins.resources  # noqa: F401 - registers the ADI resource classes
from adi_lg_plugins.agent.deployed import DeployedConfig
from adi_lg_plugins.agent.redact import REDACTED
from adi_lg_plugins.agent.render import expected_tags
from adi_lg_plugins.tools.netbox.discover import HostHardware

PASS, DRIFT, FAIL, UNKNOWN = "pass", "drift", "fail", "unknown"


@dataclass
class Item:
    kind: str  # a connection kind, or netbox/config/tags/place/catalog/coordinator
    item: str  # a DUT port name for connections, else a short key
    status: str
    message: str


@dataclass
class Outcome:
    level: int
    status: str
    items: list[Item]


def _rollup(items: list[Item]) -> str:
    statuses = {i.status for i in items}
    if statuses & {DRIFT, FAIL}:
        return DRIFT
    return UNKNOWN if UNKNOWN in statuses else PASS


def _outcome(level: int, items: list[Item]) -> Outcome:
    return Outcome(level, _rollup(items), items)


def outcome_payload(board: str, outcome: Outcome) -> dict:
    return {
        "board": board,
        "level": outcome.level,
        "status": outcome.status,
        "items": [
            {"kind": i.kind, "item": i.item, "status": i.status, "message": i.message}
            for i in outcome.items
        ],
    }


# --- check 1 -----------------------------------------------------------------------------


def _by_class(resources: dict) -> dict[str, list[dict]]:
    """{class: [params]} for one set of groups' resources.

    A resource's class is its ``cls`` parameter, else its name (labgrid's rule).
    """
    result: dict[str, list[dict]] = {}
    for name, params in resources.items():
        params = dict(params) if isinstance(params, dict) else {}
        cls = str(params.pop("cls", name))
        result.setdefault(cls, []).append(params)
    return result


def _names_by_class(resources: dict) -> dict[str, set[str]]:
    """{class: {resource names}} for one set of groups' resources."""
    result: dict[str, set[str]] = {}
    for name, params in resources.items():
        cls = str(params.get("cls", name)) if isinstance(params, dict) else str(name)
        result.setdefault(cls, set()).add(str(name))
    return result


def _check_names(rendered: dict, deployed: DeployedConfig, groups: list[str]) -> Item | None:
    """DRIFT when, for some class, the rendered and deployed resource names differ."""
    want: dict[str, set[str]] = {}
    for resources in rendered.values():
        for cls, names in _names_by_class(resources).items():
            want.setdefault(cls, set()).update(names)
    have: dict[str, set[str]] = {}
    for g in groups:
        for cls, names in _names_by_class(deployed.groups.get(g) or {}).items():
            have.setdefault(cls, set()).update(names)
    classes = [c for c in sorted(set(want) | set(have)) if want.get(c, set()) != have.get(c, set())]
    if not classes:
        return None

    def show(side: dict[str, set[str]]) -> str:
        return "; ".join(f"{c}: {', '.join(sorted(side.get(c, set()))) or '-'}" for c in classes)

    return Item(
        "config",
        "names",
        DRIFT,
        f"resource names differ: rendered {show(want)}, deployed {show(have)}",
    )


def _key(params: dict) -> str:
    return json.dumps(params, sort_keys=True, default=str)


@functools.cache
def _defaults(cls: str) -> dict:
    """The non-null attrs defaults of labgrid resource class ``cls``; {} when it is unknown."""
    klass = target_factory.resources.get(cls)
    if klass is None or not attr.has(klass):
        return {}
    return {
        f.name: f.default
        for f in attr.fields(klass)
        if f.default is not attr.NOTHING
        and f.default is not None
        and not isinstance(f.default, attr.Factory)  # type: ignore[arg-type]
    }


def _is_default(cls: str, key: str, value) -> bool:
    defaults = _defaults(cls)
    if key not in defaults:
        return False
    default = defaults[key]
    # 5 == 5.0 counts as equal, but True == 1 does not
    return isinstance(value, bool) == isinstance(default, bool) and value == default


def _compare_class(cls: str, want: list[dict], have: list[dict]) -> Item:
    # Secret values are redacted on at least one side; leave those keys out of the comparison.
    skip = {k for p in want + have for k, v in p.items() if v == REDACTED}

    # A null is treated as an absent key: every key a template can render as null defaults to
    # None in its resource, so a hand file omitting it means the same. Known exceptions
    # (KuiperRelease/CloudsmithRelease cache_path, Kasa username/password default non-None)
    # are never rendered null; a hand file writing them as an explicit null is not supported.
    # Likewise a value equal to the resource class's default means the same as no key: a hand
    # file spelling out HomeAssistantOutlet delay: 5.0 matches a render that omits it.
    def keep(k, v) -> bool:
        return k not in skip and v is not None and not _is_default(cls, k, v)

    want = [{k: v for k, v in p.items() if keep(k, v)} for p in want]
    have = [{k: v for k, v in p.items() if keep(k, v)} for p in have]
    if not have:
        return Item("config", cls, DRIFT, "rendered from NetBox but not in the deployed config")
    if not want:
        return Item("config", cls, DRIFT, "in the deployed config but not rendered from NetBox")
    left = sorted(want, key=_key)
    right = sorted(have, key=_key)
    for p in list(left):  # drop exact matches
        if p in right:
            left.remove(p)
            right.remove(p)
    if not left and not right:
        return Item("config", cls, PASS, "rendered and deployed resources match")
    if len(want) != len(have):
        return Item("config", cls, DRIFT, f"rendered {len(want)}, deployed {len(have)}")
    keys = sorted(
        {
            k
            for a, b in zip(left, right, strict=True)
            for k in set(a) | set(b)
            if a.get(k) != b.get(k)
        }
    )
    return Item("config", cls, DRIFT, f"differs in {', '.join(keys)}")


def _check_config(rendered, deployed, groups, render_error: str | None = None) -> list[Item]:
    if rendered is None:
        why = f" ({render_error})" if render_error else ""
        return [Item("config", "config", UNKNOWN, f"the board spec could not be rendered{why}")]
    if deployed is None:
        return [
            Item("config", "config", UNKNOWN, "no exporter config on this host serves the place")
        ]
    if deployed.error:
        return [
            Item(
                "config",
                "config",
                UNKNOWN,
                f"the exporter config could not be read: {deployed.error}",
            )
        ]
    want: dict[str, list[dict]] = {}
    for resources in rendered.values():
        for cls, plist in _by_class(resources).items():
            want.setdefault(cls, []).extend(plist)
    have: dict[str, list[dict]] = {}
    for g in groups:
        for cls, plist in _by_class(deployed.groups.get(g) or {}).items():
            have.setdefault(cls, []).extend(plist)
    items = [
        _compare_class(c, want.get(c, []), have.get(c, [])) for c in sorted(set(want) | set(have))
    ]
    names = _check_names(rendered, deployed, groups)
    bad = [i for i in items if i.status != PASS] + ([names] if names else [])
    if bad:
        return bad
    return [Item("config", "config", PASS, "rendered and deployed resources match")]


def _check_tags(spec: dict, place: dict | None, places_known: bool) -> list[Item]:
    expected = expected_tags(spec)
    if place is None:
        why = "no place to compare tags with"
        return [Item("tags", k, UNKNOWN, why) for k in sorted(expected)] or [
            Item("tags", "tags", UNKNOWN, why)
        ]
    actual = place.get("tags") or {}
    items = []
    for k in sorted(expected):
        if k not in actual:
            items.append(Item("tags", k, DRIFT, f"place has no tag {k}, spec says {expected[k]}"))
        elif str(actual[k]) != str(expected[k]):
            items.append(
                Item("tags", k, DRIFT, f"place tag is {actual[k]}, spec says {expected[k]}")
            )
        else:
            items.append(Item("tags", k, PASS, "place tag matches the board spec"))
    extra = sorted(str(k) for k in actual if k not in expected)
    if extra:
        # keys only: a tag value is free text set on the coordinator
        items.append(
            Item("tags", "extra", DRIFT, f"place has tags the spec does not: {', '.join(extra)}")
        )
    return items or [Item("tags", "tags", PASS, "the spec implies no tags")]


def _check_place(
    spec: dict,
    place: dict | None,
    places_known: bool,
    exporter: str | None = None,
    groups: list[str] | None = None,
) -> Item:
    name = spec.get("board") or "place"
    if place is None:
        if not places_known:
            return Item("place", name, UNKNOWN, "the coordinator's places are not known")
        return Item("place", name, DRIFT, "place does not exist on the coordinator")
    if not place.get("matches"):
        return Item("place", name, DRIFT, "place exists but has no matches")
    matches = place["matches"]
    if len(matches) != 1:
        return Item("place", name, DRIFT, f"place has {len(matches)} matches, expected exactly one")
    (match,) = matches
    if match.get("rename"):
        return Item("place", name, DRIFT, "the place match renames the resource")
    if exporter is not None and match.get("exporter") != exporter:
        return Item(
            "place",
            name,
            DRIFT,
            f"place match is for exporter {match.get('exporter')}, expected {exporter}",
        )
    if groups and match.get("group") not in groups:
        return Item(
            "place",
            name,
            DRIFT,
            f"place match group {match.get('group')} is not a deployed group ({', '.join(groups)})",
        )
    return Item("place", name, PASS, "place has one match for the deployed exporter group")


def _check_catalog(spec: dict, catalog: dict | None) -> Item:
    chip, carrier = spec.get("chip"), spec.get("carrier")
    key = chip or "chip/carrier"
    if catalog is None:
        return Item("catalog", key, UNKNOWN, "the coordinator catalog is not known")
    if not chip or not carrier:
        return Item("catalog", key, UNKNOWN, "NetBox has no chip or carrier for the board")
    for part, entry in (catalog.get("boards") or {}).items():
        names = {part.lower(), *(str(a).lower() for a in (entry.get("aliases") or []))}
        if chip.lower() not in names:
            continue
        if carrier.lower() in {c.lower() for c in (entry.get("carriers") or {})}:
            return Item(
                "catalog",
                key,
                PASS,
                f"chip {chip} and carrier {carrier} are in the coordinator catalog",
            )
        return Item(
            "catalog", key, DRIFT, f"carrier {carrier} is not in the catalog for chip {chip}"
        )
    return Item("catalog", key, DRIFT, f"chip {chip} is not in the coordinator catalog")


def check_records(
    spec: dict,
    rendered: dict[str, dict] | None,
    deployed: DeployedConfig | None,
    groups: list[str],
    place: dict | None,
    catalog: dict | None,
    places_known: bool = True,
    render_error: str | None = None,
    exporter: str | None = None,
) -> Outcome:
    """Level 1: NetBox, the rendered exporter config, the place and the catalog agree.

        ``places_known`` is False when the coordinator could not be asked, so a missing
        place is ``unknown`` rather than ``drift``. ``render_error`` is the type name of an
        exception the renderer raised, shown in the config item. ``exporter`` is the exporter
    name the place's one match must name (``dut-<board>`` for a switched board); None skips
    only that equality.
    """
    items: list[Item] = []
    missing = spec.get("missing") or []
    for m in missing:
        items.append(Item("netbox", str(m), DRIFT, f"NetBox is missing {m}"))
    if not missing:
        items.append(
            Item("netbox", "missing", PASS, "NetBox has every field and connection the setup needs")
        )
    items += _check_config(rendered, deployed, groups, render_error)
    items += _check_tags(spec, place, places_known)
    items.append(_check_place(spec, place, places_known, exporter, groups))
    items.append(_check_catalog(spec, catalog))
    return _outcome(1, items)


# --- check 2 -----------------------------------------------------------------------------


def _port(conn: dict, default: str) -> str:
    return str(conn.get("dut_port") or default)


def _check_coordinator(resources, exporter, groups) -> Item:
    key = groups[0] if groups else (exporter or "coordinator")
    if resources is None:
        return Item("coordinator", key, UNKNOWN, "the coordinator's resources are not known")
    if not exporter or not groups:
        return Item("coordinator", key, UNKNOWN, "no exporter group to look for on the coordinator")
    mine = [r for r in resources if r.get("exporter") == exporter and r.get("group") in groups]
    if not mine:
        return Item("coordinator", key, FAIL, f"no resources of exporter {exporter} are registered")
    down = [f"{r.get('cls')}/{r.get('name')}" for r in mine if not r.get("avail")]
    if down:
        return Item("coordinator", key, FAIL, f"not available: {', '.join(down)}")
    names = ", ".join(groups)
    return Item("coordinator", key, PASS, f"every resource of group {names} is available")


def check_hardware(
    spec: dict,
    hardware: HostHardware,
    resources: list[dict] | None,
    exporter: str | None,
    groups: list[str],
) -> Outcome:
    """Level 2: the hardware the spec names is on the host, and the coordinator sees it."""
    conns = spec.get("connections") or {}
    links = {a.link for a in hardware.serial}
    items: list[Item] = []

    uart = conns.get("uart")
    if uart:
        port, path = _port(uart, "uart"), uart.get("serial_path")
        if not path:
            items.append(Item("uart", port, UNKNOWN, "NetBox has no serial path for the console"))
        elif path in links:
            items.append(Item("uart", port, PASS, f"{path} is on the host"))
        else:
            items.append(Item("uart", port, FAIL, f"{path} is not on the host"))

    jtag = conns.get("jtag")
    if jtag:
        port, path = _port(jtag, "jtag"), jtag.get("serial_path")
        cable = str(path) if path and "/" not in str(path) else None
        if cable is not None and any(c.serial == cable for c in hardware.jtag):
            items.append(Item("jtag", port, PASS, f"JTAG cable {cable} is on the host"))
        elif cable is not None:
            # A cable serial, not a /dev path. Not FAIL: on-board probes only enumerate
            # while the board is powered.
            items.append(
                Item(
                    "jtag",
                    port,
                    UNKNOWN,
                    f"JTAG cable {cable} is not on the host "
                    "(on-board probes appear only while the board is on)",
                )
            )
        elif path and path not in links:
            items.append(Item("jtag", port, FAIL, f"{path} is not on the host"))
        elif not hardware.jtag:
            # Not FAIL: on-board probes only enumerate while the board is powered.
            items.append(
                Item(
                    "jtag",
                    port,
                    UNKNOWN,
                    "no JTAG cable is on the host (on-board probes appear only while the board is on)",
                )
            )
        else:
            items.append(Item("jtag", port, PASS, "a JTAG cable is on the host"))

    sd = conns.get("sd")
    if sd:
        port, serial = _port(sd, "sd"), sd.get("serial")
        if not serial:
            items.append(Item("sd", port, UNKNOWN, "NetBox has no serial for the SD mux"))
        elif serial in {m.serial for m in hardware.sdmuxes}:
            items.append(Item("sd", port, PASS, f"SD mux {serial} is on the host"))
        else:
            items.append(Item("sd", port, FAIL, f"SD mux {serial} is not on the host"))

    powers = conns.get("power") or []
    for p in powers:
        items.append(Item("power", _port(p, "power"), UNKNOWN, "not checked in phase 1"))
    if not powers:
        items.append(Item("power", "power", UNKNOWN, "not checked in phase 1"))

    items.append(_check_coordinator(resources, exporter, groups))
    return _outcome(2, items)
