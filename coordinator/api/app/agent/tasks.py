"""The agent's predefined tasks.

A task is defined here in code: what to look for, which read tools it gets,
which actions it may propose. The database only holds whether a task is
switched on, its schedule and when it ran.
"""

from __future__ import annotations

from dataclasses import dataclass

READ_TOOLS = (
    "list_places",
    "get_place",
    "list_exporters",
    "list_resources",
    "list_reservations",
    "recent_events",
    "dashboard_settings",
    "health_summary",
    "board_catalog",
    "netbox_place_info",
)
REPORTING = ("report_finding", "propose_fix")

# Zero-argument safe actions the cleanup task runs in code before the model
# looks at anything: retention needs no judgement.
HOUSEKEEPING = (
    "prune_events",
    "prune_health_runs",
    "prune_agent_runs",
    "remove_stale_recovery_uploads",
)


@dataclass(frozen=True)
class TaskDef:
    id: str
    title: str
    description: str
    default_cron: str
    instructions: str
    tools: tuple[str, ...] = READ_TOOLS + REPORTING
    actions: tuple[str, ...] = ()
    # Safe actions are applied at once instead of waiting for approval.
    auto_apply_safe: bool = False
    housekeeping: tuple[str, ...] = ()
    # Not run (and the model not asked) while this dashboard has no NetBox.
    requires_netbox: bool = False


LABGRID_CONFIG = TaskDef(
    id="labgrid-config",
    title="Labgrid configuration check",
    description="Looks for places and exporters that are set up wrongly: matches that select "
    "nothing, duplicate matches, missing tags, places left disabled, stale reservations.",
    default_cron="0 6 * * *",
    instructions="""\
Check the labgrid coordinator's places, exporters and reservations for configuration problems.

Look for:
- A place match that selects no resource (resources: 0). Check its exporter with
  list_exporters. If the exporter is listed under not_connected_but_seen_before it is
  offline, not misconfigured: report that the exporter is down and since when, and do
  not propose deleting its matches or places unless it has been gone for weeks. Only an
  exporter the dashboard has never seen points to a wrong match.
- Two places whose matches select the same resources, or the same match twice on a place.
- A place with resources but without the tags a board needs to be usable from CI
  (for example boot-strategy, daughter-board, carrier). Take valid daughter-board and
  carrier values from board_catalog; do not invent tag values.
- A place carrying a `disabled` tag. Report it (info) with the reason in the tag; do not
  propose a change for it.
- A place with no matches at all that is not acquired.
- A reservation that has been waiting for a very long time, or whose owner has had no
  activity in the Event Log for days.

A place that is acquired is in use. Do not propose releasing it unless the Event Log and
the hold's age together make a strong case that it was forgotten, and say so in the reason.
""",
    actions=(
        "delete_place_match",
        "set_place_tags",
        "cancel_reservation",
        "release_place",
        "delete_place",
    ),
)

DASHBOARD_SETTINGS = TaskDef(
    id="dashboard-settings",
    title="Dashboard settings check",
    description="Looks for dashboard settings that point at places which no longer exist, "
    "and board health schedules that fail every time.",
    default_cron="10 6 * * *",
    instructions="""\
Check the dashboard's own settings (dashboard_settings, health_summary) against the places
that exist (known_places).

Look for:
- A board health schedule that lists a place which is not in known_places. ('*' means
  every place and is fine.)
- A per-place hold limit for a place that is not in known_places.
- An acquisition record for a place that is not in known_places, or for a place the
  dashboard does not hold any more.
- A board health schedule whose recent runs all failed, or that is enabled but has not
  run although its time has passed. Report these; there is no action for them.
""",
    actions=(
        "remove_place_from_health_schedule",
        "clear_hold_limit_override",
        "delete_orphan_acquisition_row",
    ),
)

CLEANUP = TaskDef(
    id="cleanup",
    title="Cleanup",
    description="Removes leftovers: expired log data, stale upload files, records and holds "
    "that belong to nothing. Low-risk items are cleaned at once; anything that touches a "
    "place someone may be using is proposed for approval.",
    default_cron="20 6 * * *",
    instructions="""\
Clean up leftovers. The dashboard has already run its routine housekeeping (listed in the
first message); do not propose those actions again.

Look for, and propose a fix for each one you can confirm from the data:
- An acquisition record for a place that no longer exists, or that the dashboard no longer
  holds (delete_orphan_acquisition_row).
- A per-place hold limit for a place that no longer exists (clear_hold_limit_override).
- A place held by the dashboard itself (holder ends in the dashboard's own name) that has
  no acquisition record (release_orphaned_api_hold).
- A board health schedule listing a place that no longer exists
  (remove_place_from_health_schedule).
- A place that is not acquired, has no resources and, judging by the Event Log, has not
  been used for a long time (delete_place). Be conservative: an exporter that is only
  offline (list_exporters: not_connected_but_seen_before) makes its places look empty.

Report what you cleaned and what you left for approval.
""",
    actions=(
        "delete_orphan_acquisition_row",
        "clear_hold_limit_override",
        "release_orphaned_api_hold",
        "remove_place_from_health_schedule",
        "delete_place_match",
        "delete_place",
    ),
    auto_apply_safe=True,
    housekeeping=HOUSEKEEPING,
)

NETBOX_REPORTS = TaskDef(
    id="netbox-reports",
    title="NetBox reports",
    description="Reads what the agents on the exporter hosts reported to NetBox: boards whose "
    "last apply failed, changes waiting for a decision in NetBox, boards and places that "
    "exist on one side only. Reports only; those fixes are decided in NetBox. Needs NetBox.",
    default_cron="30 6 * * *",
    instructions="""\
Summarise what the host agents (adi-lg agent, one per exporter host) reported to NetBox.
They compare each host with NetBox on their own schedule; you do not re-check hosts, you
read their results with netbox_boards and netbox_proposals and rank them for an admin.

Look for:
- A board whose apply_status is "failed": error. Quote apply_message, which is the host
  agent's own reason.
- A board whose apply_status is "pending": info. Quote apply_message; it says what the
  host agent is waiting for (for example a place to be released, or the agent's next run).
  Pending is normal for a while and is not a sign that anything is broken.
- last_successful_apply is the time of the last apply that succeeded, not when the
  current status was set. Mention it as that if it helps; never take an old value as a
  sign that a host agent has stopped. NetBox does not record when a host agent last
  reported, so do not claim that one is or is not running.
- Open proposals (netbox_proposals): one finding per board, listing each proposal's kind
  and summary. "applicable": false means NetBox cannot apply it by itself and someone has
  to look at the host: warning. Otherwise info.
- A board in state "active" with has_place false: warning, NetBox expects a labgrid place
  that does not exist. Boards in state "onboarding" or "pending" are still being set up:
  do not report them for a missing place.
- places_without_a_board: info, one finding listing them; those places are not in NetBox.
- Boards in state "unmanaged" that do have a place: leave them out unless something above
  applies.

Rules:
- Every finding names the board and includes its NetBox link, so the admin can act there.
- Proposals and applies are approved, dismissed and retried in NetBox, never here. Say so
  once in the summary; do not tell the admin to use this page for them.
- If a tool answers "configured": false or "plugin_installed": false, or with an error,
  report that once (severity warning for an error) and stop: there is nothing to read.
- Both NetBox tools answer in pages. While next_offset is not null, call the tool again
  with that offset before you conclude; "counts" already covers every board.
- places_without_a_board lists all such places when it has as many names as
  places_without_a_board_total says; otherwise report the total and the names you have.
- Use list_places or list_exporters only to add context to a finding, for example whether
  the board's exporter host is connected.
""",
    tools=(
        "netbox_boards",
        "netbox_proposals",
        "netbox_place_info",
        "list_places",
        "get_place",
        "list_exporters",
        "report_finding",
    ),
    requires_netbox=True,
)

TASKS: dict[str, TaskDef] = {
    t.id: t for t in (LABGRID_CONFIG, DASHBOARD_SETTINGS, CLEANUP, NETBOX_REPORTS)
}


def default_crons() -> dict[str, str]:
    return {t.id: t.default_cron for t in TASKS.values()}
