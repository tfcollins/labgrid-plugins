"""``adi-lg agent once``: one agent cycle (report, and apply managed boards)."""

from __future__ import annotations

import json
import logging
import shlex
import socket

import click
import yaml

from adi_lg_plugins.agent import cycle as _cycle
from adi_lg_plugins.agent.clients import NetBoxError, NetBoxUnavailable
from adi_lg_plugins.agent.cycle import AgentConfig, run_cycle
from adi_lg_plugins.agent.render import RenderError, expected_tags, render_spec
from adi_lg_plugins.hw_ci.power import POWER_TYPES
from adi_lg_plugins.tools.netbox import client as _nbclient
from adi_lg_plugins.tools.netbox.discover import discover_local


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
    applies = [a["status"] for a in report.get("applies") or []]
    if applies:
        line += "; applies: " + ", ".join(f"{s} {applies.count(s)}" for s in sorted(set(applies)))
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
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the report as JSON instead of posting it; change nothing on the host or "
    "the coordinator (applies say what would be done).",
)
def once(dry_run: bool):
    """Run one cycle and post the report to NetBox.

    Then applies the boards NetBox marks managed on this host (see ``cycle``). Exits 1
    (nothing posted) when NetBox is down or refuses, and 2 (report posted) when the
    coordinator is unreachable, the coordinator login fails while boards need applying, or no
    coordinator place matches this host's exporters.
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


def _fail(message: str) -> SystemExit:
    click.echo(message)
    return SystemExit(1)


def _needed_env(spec: dict) -> list[str]:
    """Credential variable names of the board's power type (names only)."""
    power = ((spec.get("connections") or {}).get("power") or [{}])[0]
    found = _nbclient.power_answers(power.get("settings"))
    if not found:
        return []
    return [c.env for c in POWER_TYPES[found[0]].credentials]


@agent_group.command("render")
@click.argument("board")
@click.option(
    "--place-commands",
    is_flag=True,
    help="Print only the labgrid-client commands that create the coordinator place.",
)
@click.option(
    "--exporter",
    default=None,
    help="The exporter's name on the coordinator (labgrid-exporter -n); "
    "defaults to this host's name.",
)
def render(board: str, place_commands: bool, exporter: str | None):
    """Print the exporter config NetBox's spec for BOARD implies.

    Credentials stay environment references (``{{ env["VAR"] }}``); the variables the
    exporter needs are listed after the YAML. With --place-commands only the shell
    commands are printed, so the output can be run as is. Exits 1 with one line on any error.
    """
    try:
        cfg = AgentConfig.from_env()
        spec = _cycle.make_client(cfg).spec(board)
        if spec is None:
            raise _fail(f"NetBox has no device named {board}")
        groups = render_spec(spec, discover_local(cfg.root), cfg.exporter_configs_dir, redact=False)
    except SystemExit:
        raise
    except NetBoxUnavailable as e:
        raise _fail(f"NetBox unavailable: {e}") from e
    except NetBoxError as e:
        raise _fail(f"NetBox refused the request: {e}") from e
    except RenderError as e:
        raise _fail(f"cannot render {board}: {e}") from e
    except (ValueError, RuntimeError, OSError) as e:
        lines = str(e).splitlines()
        raise _fail(f"{type(e).__name__}: {lines[0][:150]}" if lines else type(e).__name__) from e
    if not place_commands:
        click.echo(yaml.safe_dump(groups, sort_keys=False).rstrip())
        env = _needed_env(spec)
        if env:
            click.echo(f"# needs env: {', '.join(env)}")
        return
    place = f"labgrid-client -p {shlex.quote(board)}"
    name = exporter or socket.gethostname()
    click.echo(f"{place} create")
    for group in groups:
        click.echo(f"{place} add-match {shlex.quote(f'{name}/{group}/*')}")
    tags = expected_tags(spec)
    if tags:
        pairs = " ".join(shlex.quote(f"{k}={v}") for k, v in tags.items())
        click.echo(f"{place} set-tags {pairs}")
