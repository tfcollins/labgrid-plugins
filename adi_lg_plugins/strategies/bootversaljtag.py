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
import os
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
        soft_off: Alias of ``powered_off`` used by test teardown to release the board.
    """

    unknown = 0
    powered_off = 1
    jtag_ready = 2
    booted = 3
    shell = 4
    recovery = 5
    soft_off = 6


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
        local_boot_bin: BOOT.BIN to install (env ``LG_SM_BITSTREAM``). With the other
            ``local_*`` files, enables staging: the board boots its current image, the
            files are copied into ``boot_partition`` over SSH (written as ``*.new``, then
            renamed), and JTAG resets the board into the new files. Needs the ``ssh``
            binding; an image that cannot boot cannot be staged (JTAG recovery mode only
            parks the board).
        local_kernel: Kernel ``Image`` to install (env ``LG_SM_KERNEL``).
        local_device_tree: Device tree to install as ``remote_device_tree``
            (env ``LG_SM_DT``).
        boot_partition: Directory of the SD card's boot partition on the board.
        remote_boot_bin: File name written for ``local_boot_bin``.
        remote_kernel: File name written for ``local_kernel``.
        remote_device_tree: File name written for ``local_device_tree``.
        stage_timeout: Seconds allowed per SSH command or transfer.
        discover_ip: After each boot, log in on the console, read the board's IP address
            and point the ``ssh`` driver at it. A board on DHCP gets a new lease from time
            to time, so the exporter's static ``NetworkService.address`` goes stale. Needs
            the ``ssh`` binding; set False for a board with a fixed address.
        ip_timeout: Seconds to wait for the board to get an address.
    """

    bindings = {
        "power": "PowerProtocol",
        "jtag": "XilinxJTAGDriver",
        "shell": "ADIShellDriver",
        "ssh": {"SSHDriver", None},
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
    local_boot_bin = attr.ib(default=None)
    local_kernel = attr.ib(default=None)
    local_device_tree = attr.ib(default=None)
    boot_partition = attr.ib(default="/boot")
    remote_boot_bin = attr.ib(default="BOOT.BIN")
    remote_kernel = attr.ib(default="Image")
    remote_device_tree = attr.ib(default="system.dtb")
    stage_timeout = attr.ib(default=180)
    discover_ip = attr.ib(default=True)
    ip_timeout = attr.ib(default=60)
    _staged = attr.ib(default=False, init=False)

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self.local_boot_bin = os.environ.get("LG_SM_BITSTREAM") or self.local_boot_bin
        self.local_kernel = os.environ.get("LG_SM_KERNEL") or self.local_kernel
        self.local_device_tree = os.environ.get("LG_SM_DT") or self.local_device_tree
        self.stage_timeout = int(os.environ.get("LG_SM_STAGE_TIMEOUT") or self.stage_timeout)

    def _stage_files(self):
        """(local path, remote name) pairs for the files to install."""
        pairs = [
            (self.local_boot_bin, self.remote_boot_bin),
            (self.local_kernel, self.remote_kernel),
            (self.local_device_tree, self.remote_device_tree),
        ]
        return [(local, name) for local, name in pairs if local]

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

    def _stage_boot_files(self):
        """Copy the boot files into the boot partition of the running board."""
        if self.ssh is None:
            raise StrategyError("staging boot files needs an SSHDriver ('ssh' binding)")
        files = self._stage_files()
        for local, _ in files:
            if not os.path.isfile(local):
                raise StrategyError(f"Local boot file {local} does not exist")
        self.target.activate(self.ssh)
        for local, name in files:
            final = f"{self.boot_partition.rstrip('/')}/{name}"
            self.logger.info(f"Installing {local} as {final}")
            # A new name first, so an interrupted copy never leaves a truncated BOOT.BIN.
            self.ssh.put(local, final + ".new")
            self.ssh.run_check(f"mv -f '{final}.new' '{final}'", timeout=self.stage_timeout)
        self.ssh.run_check("sync", timeout=self.stage_timeout)

    def _refresh_ssh_address(self):
        """Point the ssh driver at the address the booted board actually got.

        The console is logged in only for the lookup and closed again, so the
        next reset still starts from an open, not logged-in console.
        """
        if self.ssh is None or not self.discover_ip:
            return
        # A control master opened before a reboot is dead and may name an old address.
        self.target.deactivate(self.ssh)
        self._close_console()
        self.target.activate(self.shell)
        try:
            deadline = time.monotonic() + self.ip_timeout
            while True:
                try:
                    addresses = self.shell.get_ip_addresses()
                except Exception as exc:  # no default route yet: DHCP still running
                    addresses = []
                    self.logger.debug(f"IP lookup failed: {exc}")
                if addresses:
                    break
                if time.monotonic() >= deadline:
                    raise StrategyError(f"board got no IP address within {self.ip_timeout}s")
                time.sleep(2)
        finally:
            self._close_console()
        address = str(addresses[0].ip)
        self.logger.info(f"Board address {address} (was {self.ssh.networkservice.address})")
        self._set_ssh_address(address)

    def _set_ssh_address(self, address):
        """Make ``address`` stick as the ssh driver's target.

        A resource that came from a coordinator is refreshed from its remote entry on every
        poll of the place, which would put the exporter's static address straight back.
        Update the entry too, so the lookup result survives the poll.
        """
        service = self.ssh.networkservice
        service.address = address
        entry = getattr(service, "_remote_entry", None)
        params = getattr(entry, "data", {}).get("params") if entry is not None else None
        if isinstance(params, dict):
            params["address"] = address

    def _boot_and_stage(self):
        """Boot, install any staged files, and reboot into them; True when Linux is up."""
        if not self._boot_once():
            return False
        self._refresh_ssh_address()
        if self._staged or not self._stage_files():
            return True
        self._stage_boot_files()
        self._staged = True
        self._close_console()
        if not self._boot_once():
            return False
        self._refresh_ssh_address()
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

        elif status in (Status.powered_off, Status.soft_off):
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
                if self._boot_and_stage():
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
