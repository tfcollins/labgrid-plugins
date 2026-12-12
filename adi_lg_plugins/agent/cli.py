"""``adi-lg agent once``: one report-only agent cycle."""

from __future__ import annotations

import json
import logging

import click

from adi_lg_plugins.agent.clients import NetBoxError, NetBoxUnavailable
from adi_lg_plugins.agent.cycle import AgentConfig, run_cycle


@click.group("agent")
def agent_group():
    """The report-only agent: compares NetBox's board specs with this host."""


def _summary(result) -> str:
    report, response = result.report, result.response or {}
    statuses = [c["status"] for c in report["checks"]]
    line = (
        f"posted report for {report['host']}: {len({c['board'] for c in report['checks']})} boards, "
        f"{len(report['proposals'])} proposals, "
        + ", ".join(f"{s} {statuses.count(s)}" for s in sorted(set(statuses)))
    )
    if "checks" in response or "errors" in response:
        props = response.get("proposals") if isinstance(response.get("proposals"), dict) else {}
        line += (
            f"; NetBox stored {response.get('checks', 0)} checks, "
            f"skipped {response.get('skipped', 0)}, "
            f"{len(response.get('errors') or [])} errors, "
            + ", ".join(
                f"{k} {props[k]}" for k in ("created", "updated", "obsoleted") if k in props
            )
        ).rstrip(", ")
    return line


@agent_group.command("once")
@click.option("--dry-run", is_flag=True, help="Print the report as JSON instead of posting it.")
def once(dry_run: bool):
    """Run one cycle and post the report to NetBox.

    Exits 1 (nothing posted) when NetBox is down or refuses, and 2 (report posted) when
    the coordinator is unreachable or no coordinator place matches this host's exporters.
    """
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        result = run_cycle(AgentConfig.from_env(), dry_run=dry_run)
    except NetBoxUnavailable as e:
        click.echo(f"NetBox unavailable: {e}")
        raise SystemExit(1) from e
    except (ValueError, RuntimeError, OSError) as e:
        # bad token, probe failure, unreadable configs: a line, never a traceback
        # (str(e) of a token error never holds the token; keep it short regardless)
        click.echo(
            f"{type(e).__name__}: {str(e).splitlines()[0][:150] if str(e) else ''}".rstrip(": ")
        )
        raise SystemExit(1) from e
    except NetBoxError as e:
        click.echo(f"NetBox refused the request: {e}")
        raise SystemExit(1) from e
    if dry_run:
        click.echo(json.dumps(result.report, indent=2))
    else:
        click.echo(_summary(result))
    if result.errors:
        click.echo(f"ERROR {'; '.join(result.errors)}")
        raise SystemExit(2)
