"""The agent's read-only tools.

Everything here only reads. The two reporting tools (``report_finding`` and
``propose_fix``) are declared here so the model sees them, but the runner
handles them: they write to the agent's own tables and nothing else.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..netbox import describe_failure
from .context import AgentContext, match_pattern, matched_resources

logger = logging.getLogger(__name__)

# Cap on one tool answer, in characters, so a large fleet cannot fill the context.
MAX_TOOL_OUTPUT = 12_000

# user:password@ in a URL, as some power and serial resources carry it.
_URL_CREDENTIALS = re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")
_SECRET_KEY = re.compile(
    r"pass|token|secret|credential|private|community|psk|(^|[_-])key$|api_?key", re.IGNORECASE
)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[[AgentContext, dict], Awaitable[Any]]


TOOLS: dict[str, Tool] = {}


def _obj(properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": properties or {},
        "required": required or [],
        "additionalProperties": False,
    }


def _tool(name: str, description: str, parameters: dict | None = None):
    def register(handler):
        TOOLS[name] = Tool(
            name=name, description=description, parameters=parameters or _obj(), handler=handler
        )
        return handler

    return register


def _redact(value):
    """Resource parameters without what looks like a credential, at any depth."""
    if isinstance(value, dict):
        return {
            k: ("<redacted>" if _SECRET_KEY.search(str(k)) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        return _URL_CREDENTIALS.sub(r"\1<redacted>@", value)
    return value


def _need(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"'{key}' is required")
    return value.strip()


def _resource(r) -> dict:
    return {
        "exporter": r.exporter,
        "group": r.group,
        "cls": r.cls,
        "name": r.name,
        "available": r.avail,
        "acquired": r.acquired,
        "params": _redact(r.params),
    }


def _place(place, resources: list) -> dict:
    return {
        "name": place.name,
        "tags": place.tags,
        "comment": place.comment,
        "aliases": place.aliases,
        "acquired": place.acquired,
        "acquired_at": place.acquired_at,
        "reservation": place.reservation,
        "created": place.created,
        "changed": place.changed,
        "matches": [
            {
                "pattern": match_pattern(m),
                "rename": m.rename,
                "resources": len(matched_resources(resources, m)),
            }
            for m in place.matches
        ],
    }


@_tool(
    "list_places",
    "All labgrid places: tags, who holds each (acquired, acquired_at as Unix time), and every "
    "match pattern with the number of resources it currently selects (0 = matches nothing).",
)
async def _list_places(ctx: AgentContext, _args: dict):
    resources = ctx.client.get_resources()
    places = sorted(ctx.client.get_places(), key=lambda p: p.name)
    return {"now": time.time(), "places": [_place(p, resources) for p in places]}


@_tool(
    "get_place",
    "One place in full, with the resources its matches select.",
    _obj({"name": {"type": "string", "description": "Place name"}}, ["name"]),
)
async def _get_place(ctx: AgentContext, args: dict):
    name = _need(args, "name")
    place = ctx.client.get_place(name)
    if place is None:
        raise ValueError(f"there is no place '{name}'")
    resources = ctx.client.get_resources()
    selected: list = []
    for m in place.matches:
        for r in matched_resources(resources, m):
            if r not in selected:
                selected.append(r)
    return {**_place(place, resources), "resources": [_resource(r) for r in selected]}


@_tool(
    "list_exporters",
    "Exporters currently connected to the coordinator, with resource counts, and under "
    "'not_connected_but_seen_before' the exporters that exported resources earlier and are "
    "not connected now (with the Unix time they were last seen). An exporter in neither "
    "list has never been seen by this dashboard.",
)
async def _list_exporters(ctx: AgentContext, _args: dict):
    by_exporter: dict[str, list] = {}
    for r in ctx.client.get_resources():
        by_exporter.setdefault(r.exporter, []).append(r)
    last_seen = await ctx.recorder.get_exporter_last_seen()
    return {
        "now": time.time(),
        "exporters": [
            {
                "name": name,
                "resources": len(items),
                "available": sum(1 for r in items if r.avail),
                "groups": sorted({r.group for r in items}),
            }
            for name, items in sorted(by_exporter.items())
        ],
        "not_connected_but_seen_before": [
            {"name": name, "last_seen": seen}
            for name, seen in sorted(last_seen.items())
            if name not in by_exporter
        ],
    }


@_tool(
    "list_resources",
    "Resources exported to the coordinator, optionally for one exporter. Secret-looking "
    "parameters are redacted.",
    _obj({"exporter": {"type": "string", "description": "Only this exporter"}}),
)
async def _list_resources(ctx: AgentContext, args: dict):
    exporter = args.get("exporter") or None
    return {"resources": [_resource(r) for r in ctx.client.get_resources(exporter_filter=exporter)]}


@_tool("list_reservations", "Current reservations: owner, token, state, filters, created time.")
async def _list_reservations(ctx: AgentContext, _args: dict):
    reservations = await ctx.client.get_reservations()
    return {
        "now": time.time(),
        "reservations": [
            {
                "token": r.token,
                "owner": r.owner,
                "state": r.state,
                "created": r.created,
                "timeout": r.timeout,
                "filters": {k: v.filter for k, v in r.filters.items()},
                "allocations": r.allocations,
            }
            for r in reservations
        ],
    }


@_tool(
    "recent_events",
    "Entries from the Event Log, newest first.",
    _obj(
        {
            "hours": {"type": "number", "description": "How far back to look (default 24)"},
            "place": {"type": "string", "description": "Only this place"},
            "event_type": {"type": "string", "description": "Only this event type"},
            "limit": {"type": "integer", "description": "At most this many (default 50, max 200)"},
        }
    ),
)
async def _recent_events(ctx: AgentContext, args: dict):
    hours = float(args.get("hours") or 24)
    limit = max(1, min(int(args.get("limit") or 50), 200))
    events, total = await ctx.recorder.get_events(
        limit=limit,
        place_name=args.get("place") or None,
        event_type=args.get("event_type") or None,
        since=time.time() - hours * 3600,
    )
    return {"total": total, "events": events}


def _schedule(s) -> dict:
    return {
        "id": s.id,
        "name": s.name,
        "cron": s.cron_expression,
        "places": s.places,
        "enabled": s.enabled,
        "last_run_at": s.last_run_at,
        "next_run_at": s.next_run_at,
    }


@_tool(
    "dashboard_settings",
    "The dashboard's own settings that name places: board health schedules, per-place hold "
    "limits and the acquisition records of dashboard users, next to the list of places that "
    "exist. A schedule place of '*' means every place.",
)
async def _dashboard_settings(ctx: AgentContext, _args: dict):
    return {
        "known_places": sorted(p.name for p in ctx.client.get_places()),
        "health_schedules": [_schedule(s) for s in await ctx.health_store.list_schedules()],
        "hold_limit_default_seconds": await ctx.hold_limits.default_seconds(),
        "hold_limit_overrides": await ctx.hold_limits.overrides(),
        "acquisition_records": [
            {
                "place": a.place_name,
                "user_id": a.user_id,
                "acquired_at": a.acquired_at,
                "grace_until": a.grace_until,
            }
            for a in await ctx.place_store.list_all()
        ],
        "retention_days": {
            "events": ctx.event_retention_days,
            "health_runs": ctx.health_run_retention_days,
            "agent_runs": ctx.agent_run_retention_days,
        },
    }


def _health_run(r) -> dict:
    return {
        "id": r.id,
        "place": r.place_name,
        "status": r.status,
        "trigger": r.trigger,
        "schedule_id": r.schedule_id,
        "started_at": r.started_at,
        "error": r.error_message,
    }


@_tool(
    "health_summary",
    "Board health checks: the latest run of each place and the most recent runs overall "
    "(with the schedule that started each).",
    _obj({"limit": {"type": "integer", "description": "Recent runs to list (default 40)"}}),
)
async def _health_summary(ctx: AgentContext, args: dict):
    limit = max(1, min(int(args.get("limit") or 40), 200))
    latest = await ctx.health_store.get_latest_run_per_place()
    recent = await ctx.health_store.list_runs(limit=limit)
    return {
        "latest_run_per_place": {name: _health_run(r) for name, r in sorted(latest.items())},
        "recent_runs": [_health_run(r) for r in recent],
    }


@_tool(
    "board_catalog",
    "The board catalog: known boards (the value of a place's daughter-board tag), their "
    "aliases and the carriers each is valid on. Use it instead of guessing tag values.",
)
async def _board_catalog(ctx: AgentContext, _args: dict):
    boards = ctx.catalog.boards if ctx.catalog is not None else {}
    return {
        "boards": {
            key: {
                "aliases": entry.aliases,
                "image": entry.image,
                "carriers": sorted(entry.carriers),
            }
            for key, entry in sorted(boards.items())
        }
    }


@_tool(
    "netbox_place_info",
    "What NetBox records for the device named like a place: model, site, rack, power and "
    "console connections. 'configured': false means this dashboard has no NetBox.",
    _obj({"place": {"type": "string", "description": "Place name"}}, ["place"]),
)
async def _netbox_place_info(ctx: AgentContext, args: dict):
    place = _need(args, "place")
    if ctx.netbox is None:
        return {"configured": False}
    return (await ctx.netbox.get_place_info(place)).model_dump()


NETBOX_PROPOSAL_STATUSES = ("open", "applied", "dismissed", "stale", "obsolete")
# Most rows of one NetBox answer. A page is also filled by size, so that an
# answer is never cut by MAX_TOOL_OUTPUT: a cut row would be skipped for good.
NETBOX_PAGE = 25
_PAGE_MARGIN = 300  # characters kept free under the cap
_FIELD_MAX = 240  # longest text field of one row, as shown
_PLACE_LIST_CHARS = 2500
_OFFSET = {"type": "integer", "description": "First row to return (default 0); see next_offset"}
# Boards an admin has to look at come first, so they are on the first page.
_APPLY_ORDER = {"failed": 0, "pending": 1}


def _no_netbox(ctx: AgentContext) -> bool:
    return ctx.netbox is None or not ctx.netbox.is_configured


def _offset(args: dict) -> int:
    offset = args.get("offset") or 0
    if isinstance(offset, str) and offset.strip().isdigit():
        offset = int(offset)  # models send numbers as text now and then
    if isinstance(offset, float) and offset.is_integer():
        offset = int(offset)
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("'offset' must be a whole number, 0 or more")
    return offset


def _dumps(value) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def _clip_text(text: str, limit: int = _FIELD_MAX) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _clip(value, depth: int = 0):
    """The same shape with long texts cut and long collections counted."""
    if isinstance(value, str):
        return _clip_text(value, 120)
    if depth >= 3:
        return "…" if isinstance(value, (dict, list)) else value
    if isinstance(value, dict):
        kept = {k: _clip(v, depth + 1) for k, v in list(value.items())[:8]}
        if len(value) > 8:
            kept["(more)"] = f"{len(value) - 8} more keys"
        return kept
    if isinstance(value, list):
        return [_clip(v, depth + 1) for v in value[:8]] + (
            [f"({len(value) - 8} more)"] if len(value) > 8 else []
        )
    return value


def _short(value, limit: int = 400):
    """A NetBox JSON value without secrets, as it is or cut down when it is long."""
    value = _redact(value)
    if len(json.dumps(value, default=str, ensure_ascii=False)) <= limit:
        return value
    clipped = _clip(value)
    text = json.dumps(clipped, default=str, ensure_ascii=False, separators=(",", ":"))
    return clipped if len(text) <= 2 * limit else text[:limit] + "… (shortened)"


def _row(row: dict) -> dict:
    return {k: _clip_text(v) if isinstance(v, str) else v for k, v in row.items()}


def _paged(head: dict, tail: dict, key: str, rows: list, offset: int) -> dict:
    """An answer with as many *rows* from *offset* as fit whole under the output cap.

    At least one row and at most NETBOX_PAGE. next_offset counts the rows
    really returned, so reading on from it misses nothing.
    """
    budget = MAX_TOOL_OUTPUT - _PAGE_MARGIN - len(_dumps({**head, **tail}))
    page: list = []
    for row in rows[offset : offset + NETBOX_PAGE]:
        size = len(_dumps(row)) + 1
        if page and size > budget:
            break
        page.append(row)
        budget -= size
    end = offset + len(page)
    return {
        **head,
        "total": len(rows),
        "offset": offset,
        "returned": len(page),
        "next_offset": end if end < len(rows) else None,
        **tail,
        key: page,
    }


async def _netbox_rows(ctx: AgentContext, read) -> list | dict:
    """The rows of one NetBox list, or the answer that says why there are none."""
    if _no_netbox(ctx):
        return {"configured": False}
    try:
        rows = await read()
    except Exception as e:
        logger.warning(
            "agent could not read NetBox: %s (%s)", describe_failure(e), type(e).__name__
        )
        # httpx names the request URL in its messages; this does not.
        return {"configured": True, "error": describe_failure(e)}
    if rows is None:
        return {"configured": True, "plugin_installed": False}
    return rows


@_tool(
    "netbox_boards",
    "Every board NetBox's DUT plugin knows, as the host agents (adi-lg agent) keep it: "
    "lifecycle state, whether it is managed from NetBox, and the status and message of the "
    "last apply on its exporter host. Adds whether a labgrid place of that name exists, and "
    "the places NetBox has no board for. Boards whose apply failed or is pending come "
    "first. One call returns as many boards as fit: while next_offset is not null, call "
    "again with it. Each board has a link to its NetBox page.",
    _obj({"offset": _OFFSET}),
)
async def _netbox_boards(ctx: AgentContext, args: dict):
    offset = _offset(args)
    boards = await _netbox_rows(ctx, ctx.netbox.list_boards if ctx.netbox else None)
    if isinstance(boards, dict):
        return boards
    if not ctx.client.connected:
        # With an empty place list every board would look like it has no place.
        raise RuntimeError("the coordinator is not connected; boards cannot be compared")
    places = {p.name for p in ctx.client.get_places()}
    boards = sorted(
        boards, key=lambda b: (_APPLY_ORDER.get(b.get("apply_status"), 2), b.get("name") or "")
    )
    counts: dict[str, int] = {}
    for b in boards:
        counts[b.get("apply_status")] = counts.get(b.get("apply_status"), 0) + 1
    without = sorted(places - {b["name"] for b in boards})
    shown, used = [], 0
    for name in without:
        used += min(len(name), 80) + 3
        if shown and used > _PLACE_LIST_CHARS:
            break
        shown.append(_clip_text(name, 80))
    return _paged(
        {"configured": True, "plugin_installed": True},
        {
            "counts": counts,
            # All of them when the numbers agree; list_places has the rest otherwise.
            "places_without_a_board_total": len(without),
            "places_without_a_board": shown,
        },
        "boards",
        [_row({**b, "has_place": b["name"] in places}) for b in boards],
        offset,
    )


@_tool(
    "netbox_proposals",
    "Changes the host agents proposed to NetBox after comparing a host with NetBox: board, "
    "host, kind, summary, what was found and what NetBox says, whether NetBox can apply it. "
    "They are approved or dismissed in NetBox, not here; each has a link. One call returns "
    "as many as fit: while next_offset is not null, call again with it.",
    _obj(
        {
            "status": {
                "type": "string",
                "enum": list(NETBOX_PROPOSAL_STATUSES),
                "description": "Default: open",
            },
            "offset": _OFFSET,
        }
    ),
)
async def _netbox_proposals(ctx: AgentContext, args: dict):
    status = args.get("status") or "open"
    if status not in NETBOX_PROPOSAL_STATUSES:
        raise ValueError(f"'status' must be one of {', '.join(NETBOX_PROPOSAL_STATUSES)}")
    offset = _offset(args)

    async def read():
        return await ctx.netbox.list_proposals(status)

    proposals = await _netbox_rows(ctx, read)
    if isinstance(proposals, dict):
        return proposals
    return _paged(
        {"configured": True, "plugin_installed": True, "status": status},
        {},
        "proposals",
        [
            _row({**p, **{k: _short(p[k]) for k in ("found", "netbox") if k in p}})
            for p in proposals
        ],
        offset,
    )


# Handled by the runner; declared here so they are offered like any other tool.
REPORT_TOOLS: dict[str, dict] = {
    "report_finding": {
        "description": "Record one problem (or one notable observation) you found. Call it "
        "once per distinct finding, with enough detail for an admin to act on it.",
        "parameters": _obj(
            {
                "severity": {"type": "string", "enum": ["info", "warning", "error"]},
                "title": {"type": "string", "description": "One line"},
                "detail": {"type": "string", "description": "What you saw and what it means"},
                "place": {"type": "string", "description": "The place concerned, if any"},
            },
            ["severity", "title", "detail"],
        ),
    },
    "propose_fix": {
        "description": "Propose one fix from the list of actions in your instructions. The "
        "fix is checked immediately; it is applied at once only if it is a safe action in a "
        "task that allows that, otherwise it waits for an admin to approve or ignore it.",
        "parameters": _obj(
            {
                "action": {"type": "string", "description": "Action name"},
                "args": {"type": "object", "description": "Arguments of that action"},
                "reason": {"type": "string", "description": "Why this fix is right"},
            },
            ["action", "args", "reason"],
        ),
    },
}


def tool_specs(names: list[str] | tuple[str, ...]) -> list[dict]:
    """OpenAI ``tools`` entries for *names*, in that order. KeyError on an unknown name."""
    specs = []
    for name in names:
        if name in REPORT_TOOLS:
            description, parameters = (
                REPORT_TOOLS[name]["description"],
                REPORT_TOOLS[name]["parameters"],
            )
        else:
            description, parameters = TOOLS[name].description, TOOLS[name].parameters
        specs.append(
            {
                "type": "function",
                "function": {"name": name, "description": description, "parameters": parameters},
            }
        )
    return specs


def render(result: Any) -> str:
    """A tool answer as compact JSON, cut to the output cap."""
    text = _dumps(result)
    if len(text) > MAX_TOOL_OUTPUT:
        text = (
            text[:MAX_TOOL_OUTPUT]
            + f"... [truncated: {len(text)} characters in all; ask for less at a time]"
        )
    return text


async def call_tool(ctx: AgentContext, name: str, args: dict) -> str:
    """Run one read-only tool. Never raises: a failure is returned as ``{"error": ...}``."""
    tool = TOOLS.get(name)
    if tool is None:
        return render({"error": f"unknown tool '{name}'"})
    try:
        return render(await tool.handler(ctx, args or {}))
    except Exception as e:
        logger.info("agent tool %s failed: %s", name, e)
        return render({"error": f"{name} failed: {e}"})
