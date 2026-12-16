"""Strategy to boot an AMD Versal board whose boot mode is managed over JTAG.

The Versal BootROM takes its boot mode from the mode pins unless software sets
``use_alt`` in ``CRP.BOOT_MODE_USER``. That register is writable over JTAG, so a
board with a JTAG cable needs no switch changes: JTAG decides which device the
BootROM boots from, and it can park the board in JTAG boot mode for recovery.

Flow:

* ``jtag_ready``: power-cycle the board and wait for the Versal on the JTAG chain.
* ``booted``: with the console already open, request ``boot_mode`` (default
  ``sd0``) over JTAG, reset the system and watch the console for
  ``reached_linux_marker``. A boot that does not reach it is power-cycled and
  retried ``boot_retries`` times.
* ``recovery``: request JTAG boot mode and reset, so the BootROM stops and waits
  for a PDI over JTAG. Entered automatically when the retries run out, so a
  board that cannot boot is left in a state a JTAG client can recover.
* ``shell``: log in on the console.

Bindings: ``power`` (PowerProtocol), ``jtag`` (XilinxJTAGDriver, which needs an
``xsdb`` new enough to know the part and a route to the board's ``hw_server``)
and ``shell`` (ADIShellDriver on the board's console).
"""

import enum
import time

import attr
from labgrid.factory import target_factory
from labgrid.step import step
from labgrid.strategy import Strategy, StrategyError

from ._compat import never_retry


class Status(enum.Enum):
    """States of the Versal JTAG boot flow.

    Attributes:
        unknown: Initial state.
        powered_off: Board power is off.
        jtag_ready: Board is powered and the Versal answers on JTAG.
        booted: The configured boot mode was requested and Linux reached its marker.
        shell: Interactive shell on the console.
        recovery: Board is parked in JTAG boot mode, waiting for a JTAG client.
    """

    unknown = 0
    powered_off = 1
    jtag_ready = 2
    booted = 3
    shell = 4
    recovery = 5


@target_factory.reg_driver
@attr.s(eq=False)
class BootVersalJTAG(Strategy):
    """Boot a Versal board with the boot mode set and recovered over JTAG.

    Attributes:
        boot_mode: Mode requested over JTAG for a normal boot (``"sd0"``, ``"jtag"``
            or an integer 0-15).
        reached_linux_marker: Regex on the console that confirms Linux is up.
        boot_timeout: Seconds to wait for the marker after each reset.
        boot_retries: Extra boot attempts (each from a power cycle) before recovery.
        jtag_url: ``hw_server`` URL as seen from the host that runs xsdb.
        jtag_timeout: Seconds to wait for the Versal on the JTAG chain.
        power_off_settle_s: Pause after switching power off.
        power_on_settle_s: Pause after switching power on.
    """

    bindings = {
        "power": "PowerProtocol",
        "jtag": "XilinxJTAGDriver",
        "shell": "ADIShellDriver",
    }

    status = attr.ib(default=Status.unknown)
    boot_mode = attr.ib(default="sd0")
    reached_linux_marker = attr.ib(default="login:")
    boot_timeout = attr.ib(default=240)
    boot_retries = attr.ib(default=1)
    jtag_url = attr.ib(default="TCP:127.0.0.1:3121")
    jtag_timeout = attr.ib(default=90)
    power_off_settle_s = attr.ib(default=5)
    power_on_settle_s = attr.ib(default=8)

    def _power_cycle(self):
        self.target.activate(self.power)
        self.power.off()
        time.sleep(self.power_off_settle_s)
        self.power.on()
        time.sleep(self.power_on_settle_s)

    def _open_console(self):
        """Open the console without logging in, so no input reaches the boot."""
        self.shell.bypass_login = True
        self.target.activate(self.shell)

    def _close_console(self):
        self.target.deactivate(self.shell)
        self.shell.bypass_login = False

    def _boot_once(self):
        """Request ``boot_mode`` and reset; return True when the Linux marker shows up."""
        self._open_console()
        self.jtag.set_versal_boot_mode(self.boot_mode, reset=True, jtag_url=self.jtag_url)
        try:
            self.shell.console.expect(self.reached_linux_marker, timeout=self.boot_timeout)
        except Exception as exc:
            self.logger.error(f"Linux marker {self.reached_linux_marker!r} not seen: {exc}")
            self._close_console()
            return False
        return True

    def _enter_recovery(self):
        self.logger.warning("Parking the board in JTAG boot mode for recovery")
        self.target.activate(self.jtag)
        self.jtag.set_versal_boot_mode("jtag", reset=True, jtag_url=self.jtag_url)

    @never_retry
    @step()
    def transition(self, status, *, step):
        """Move to ``status`` (a :class:`Status` or its name; ``"shell"`` is the Linux shell).

        Raises:
            StrategyError: on an invalid transition, or when the board never boots
                (it is left in ``recovery`` first).
        """
        if not isinstance(status, Status):
            status = Status[status]

        self.logger.info(f"Transitioning to {status} (existing: {self.status})")

        if status == Status.unknown:
            raise StrategyError(f"can not transition to {status}")

        elif status == self.status:
            step.skip("nothing to do")
            return

        elif status == Status.powered_off:
            if self.status in (Status.booted, Status.shell):
                self._close_console()
            self.target.activate(self.power)
            self.power.off()
            time.sleep(self.power_off_settle_s)

        elif status == Status.jtag_ready:
            if self.status in (Status.booted, Status.shell):
                self._close_console()
            self._power_cycle()
            self.target.activate(self.jtag)
            self.jtag.wait_versal_jtag(timeout=self.jtag_timeout, jtag_url=self.jtag_url)

        elif status == Status.booted:
            attempts = int(self.boot_retries) + 1
            for attempt in range(1, attempts + 1):
                if self.status != Status.jtag_ready:
                    self.transition(Status.jtag_ready)
                if self._boot_once():
                    self.logger.info(f"Linux reached on attempt {attempt}/{attempts}")
                    break
                self.status = Status.unknown
            else:
                self._enter_recovery()
                self.status = Status.recovery
                raise StrategyError(
                    f"Versal did not reach {self.reached_linux_marker!r} in {attempts} attempt(s); "
                    "board left in JTAG boot mode"
                )

        elif status == Status.shell:
            self.transition(Status.booted)
            self._close_console()
            self.target.activate(self.shell)

        elif status == Status.recovery:
            self.target.activate(self.power)
            if self.status in (Status.booted, Status.shell):
                self._close_console()
            self._enter_recovery()

        else:
            raise StrategyError(f"no transition found from {self.status} to {status}")

        self.status = status
