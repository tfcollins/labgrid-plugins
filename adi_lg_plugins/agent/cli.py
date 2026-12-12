"""``adi-lg agent once``: one report-only agent cycle."""

from __future__ import annotations

import json
import logging

import click

from adi_lg_plugins.agent.clients import NetBoxError, NetBoxUnavailable
from adi_lg_plugins.agent.cycle import AgentConfig, run_once


@click.group("agent")
def agent_group():
    """The report-only agent: compares NetBox's board specs with this host."""


@agent_group.command("once")
@click.option("--dry-run", is_flag=True, help="Print the report as JSON instead of posting it.")
def once(dry_run: bool):
    """Run one cycle and post the report to NetBox."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        report = run_once(AgentConfig.from_env(), dry_run=dry_run)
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
        click.echo(json.dumps(report, indent=2))
        return
    statuses = [c["status"] for c in report["checks"]]
    click.echo(
        f"posted report for {report['host']}: {len({c['board'] for c in report['checks']})} boards, "
        f"{len(report['proposals'])} proposals, "
        + ", ".join(f"{s} {statuses.count(s)}" for s in sorted(set(statuses)))
    )
