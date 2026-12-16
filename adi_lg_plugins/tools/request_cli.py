"""``adi-lg request`` — the generic hardware-request CLI surface.

A thin wrapper over :func:`adi_lg_plugins.request.request`: acquire + boot a
board by part, export its interfaces (``IIO_URI`` / ``LG_PLACE`` /
``LG_CARRIER`` / ``HW_DAUGHTER`` / ``HW_CARRIER``, plus ``LG_ENV`` in
reserve mode) into a child command's environment, run the command, and
release the board. Request-layer exceptions
map to stable exit codes so CI can tell an infra problem from a real test
failure.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import click
from rich.console import Console

from adi_lg_plugins.request import (
    BoardUnavailable,
    NoMatchingBoard,
    ProvisionError,
    request,
)
from adi_lg_plugins.request.errors import (
    EXIT_NO_MATCH,
    EXIT_PROVISION,
    EXIT_UNAVAILABLE,
)

console = Console()

EXIT_INTERRUPTED = 130  # conventional 128+SIGINT; also used for SIGTERM-triggered interrupt

# Sentinel: SIGTERM handler could not be installed (e.g. not on the main thread).
_NOT_INSTALLED = object()


def _install_term_handler():
    """Make SIGTERM raise KeyboardInterrupt so a CI job-timeout triggers
    request()'s cleanup (release), exactly as Ctrl-C (SIGINT) already does.

    Returns the previous handler so the caller can restore it, or the
    ``_NOT_INSTALLED`` sentinel if installation failed (signal handlers can
    only be set from the main thread).
    """

    def _raise(signum, frame):
        raise KeyboardInterrupt(f"received signal {signum}")

    try:
        return signal.signal(signal.SIGTERM, _raise)
    except ValueError:
        return _NOT_INSTALLED


def _restore_term_handler(previous) -> None:
    if previous is _NOT_INSTALLED:
        return
    try:
        signal.signal(signal.SIGTERM, previous)
    except ValueError:
        pass


def _run_child(run_cmd: str | tuple[str, ...], env: dict) -> int:
    """Run the user command with the board's interfaces in its environment.

    Uses Popen so an interrupt (Ctrl-C / SIGTERM) stops the child before
    re-raising, letting request()'s context manager release the board.
    """
    try:
        proc = subprocess.Popen(run_cmd, shell=isinstance(run_cmd, str), env=env)
    except OSError as exc:
        click.echo(f"Could not start command: {exc}", err=True)
        return 127 if isinstance(exc, FileNotFoundError) else 126
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            # The reporting wrapper finalizes post-run SSH capture before release.
            cleanup_timeout = 60 if env.get("PRISM_CAPTURE_ACTIVE") == "true" else 10
            proc.wait(timeout=cleanup_timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise


@click.command(name="request")
@click.option("--part", required=True, help="Part / daughter-board, e.g. adrv9002")
@click.option("--carrier", default=None, help="Optional carrier filter, e.g. zcu102")
@click.option(
    "--mode",
    type=click.Choice(["uri", "flash", "reserve"]),
    default="uri",
    help=(
        "uri: boot Linux and export IIO_URI (default). flash: JTAG-flash a no-os .elf. "
        "reserve: acquire + export LG_ENV, no boot — the child drives the board"
    ),
)
@click.option(
    "--no-boot",
    "no_boot",
    is_flag=True,
    default=False,
    help="Shortcut for --mode reserve: only acquire/reserve the board without booting or provisioning it.",
)
@click.option("--bootfile", default=None, help="Pin an image version (default: catalog default)")
@click.option(
    "--firmware", default=None, help="[flash] no-os firmware .elf to JTAG-load (required)"
)
@click.option("--bitstream", default=None, help="[flash] FPGA bitstream to program before the .elf")
@click.option("--ps7-init", "ps7_init", default=None, help="[flash] ps7_init.tcl for PS init")
@click.option(
    "--validate",
    default=None,
    help="[flash] serial banner to assert (default: the IIOD server banner)",
)
@click.option(
    "--wait", default=1800, type=int, help="Seconds to wait for a free board (0=fail fast)"
)
@click.option(
    "--power-down",
    "power_down",
    is_flag=True,
    default=False,
    help="Power the board off after release (default: leave powered for the next user)",
)
@click.option("--coord", default=None, help="Coordinator host:port (default: $LG_COORDINATOR)")
@click.option(
    "--run",
    "run_cmd",
    default=None,
    help="Command to run with IIO_URI / LG_PLACE / LG_CARRIER / HW_DAUGHTER / HW_CARRIER exported",
)
@click.argument("argv", nargs=-1, type=click.UNPROCESSED)
def request_cmd(
    part,
    carrier,
    mode,
    no_boot,
    bootfile,
    firmware,
    bitstream,
    ps7_init,
    validate,
    wait,
    power_down,
    coord,
    run_cmd,
    argv,
):
    """Request a board, run a command against it, and release it.

    Pass the executable and its arguments after -- to run without a shell.
    """
    if run_cmd is not None and argv:
        raise click.UsageError("Use either --run or a command after --.")
    child_command = argv or run_cmd
    if no_boot:
        if mode != "uri" and mode != "reserve":
            raise click.UsageError("--no-boot cannot be used with --mode flash")
        mode = "reserve"

    previous = _install_term_handler()
    try:
        with request(
            part=part,
            carrier=carrier,
            mode=mode,
            bootfile=bootfile,
            firmware=firmware,
            bitstream=bitstream,
            ps7_init=ps7_init,
            validate=validate,
            wait=wait,
            coord=coord,
            power_down=power_down,
        ) as board:
            if not child_command:
                console.print(board.uri or board.place)
                return
            env = os.environ.copy()
            if board.uri:
                env["IIO_URI"] = board.uri
            # reserve mode: hand the rendered labgrid env to the child so its
            # own tooling (e.g. the labgrid pytest plugin) drives the board.
            if getattr(board, "env_path", None):
                env["LG_ENV"] = board.env_path
            env["LG_PLACE"] = board.place
            # pytest-plugin per-shard narrowing: carrier is only known after
            # reservation, so the CLI (not the workflow) must export it.
            env["HW_DAUGHTER"] = part
            if board.carrier:
                env["LG_CARRIER"] = board.carrier
                env["HW_CARRIER"] = board.carrier
            if mode == "flash":
                console.print(f"[green]Flashed + validated {board.place} (no-os)[/green]")
            elif mode == "reserve":
                console.print(f"[green]Reserved {board.place} (no boot — LG_ENV exported)[/green]")
            else:
                console.print(f"[green]Booted {board.place} -> {board.uri}[/green]")
            rc = _run_child(child_command, env)
            sys.exit(rc)
    except KeyboardInterrupt:
        console.print("[bold red]Interrupted — board released[/bold red]")
        sys.exit(EXIT_INTERRUPTED)
    except NoMatchingBoard as e:
        console.print(f"[bold red]No matching board: {e}[/bold red]")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            reason = " ".join(str(e).split())
            click.echo(f"::error title=no-board::part={part} reason={reason}")
        sys.exit(EXIT_NO_MATCH)
    except BoardUnavailable as e:
        console.print(f"[bold red]Board unavailable: {e}[/bold red]")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            reason = " ".join(str(e).split())
            click.echo(f"::error title=board-unavailable::part={part} reason={reason}")
        sys.exit(EXIT_UNAVAILABLE)
    except ProvisionError as e:
        console.print(f"[bold red]Provisioning failed: {e}[/bold red]")
        if getattr(e, "console_tail", ""):
            console.print(e.console_tail)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # Machine-readable: lets CI count boot failures distinctly from
            # test failures. Reason is collapsed to one line — multi-line
            # strategy errors (with raw console output) must not spill into
            # the workflow-command stream.
            reason = " ".join(str(e).split())
            click.echo(f"::error title=boot-failure::part={part} place={e.place} reason={reason}")
        sys.exit(EXIT_PROVISION)
    except (RuntimeError, ValueError) as e:
        console.print(f"[bold red]Error: {e}[/bold red]")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            reason = " ".join(str(e).split())
            click.echo(f"::error title=coordinator-error::reason={reason}")
        sys.exit(EXIT_UNAVAILABLE)
    finally:
        _restore_term_handler(previous)
