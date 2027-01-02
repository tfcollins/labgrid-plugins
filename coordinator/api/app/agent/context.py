"""What the agent's tools and actions work on, and the matching rule they share."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any


@dataclass
class AgentContext:
    """The API's own services, handed to every tool and action.

    Built once at startup from the same objects the routers use, so the agent
    sees and changes exactly what an admin would through the dashboard.
    """

    client: Any  # CoordinatorClient
    recorder: Any  # Recorder
    place_store: Any  # PlaceAcquisitionStore
    hold_limits: Any  # PlaceHoldLimitStore
    health_store: Any  # BoardHealthStore
    agent_store: Any  # AgentStore
    netbox: Any | None = None  # NetBoxClient
    catalog: Any | None = None  # Catalog
    api_name: str = "web-dashboard"
    event_retention_days: int = 0
    health_run_retention_days: int = 0
    agent_run_retention_days: int = 30
    recovery_upload_dir: str | None = None


def match_pattern(match) -> str:
    """A place match as labgrid writes it: exporter/group/cls[/name]."""
    parts = [match.exporter, match.group, match.cls]
    if match.name:
        parts.append(match.name)
    return "/".join(parts)


def matched_resources(resources: list, match) -> list:
    """The resources one place match selects, by labgrid's glob rules."""
    return [
        r
        for r in resources
        if fnmatchcase(r.exporter, match.exporter)
        and fnmatchcase(r.group, match.group)
        and fnmatchcase(r.cls, match.cls)
        and (not match.name or fnmatchcase(r.name, match.name))
    ]
