"""The real host and coordinator behind the apply engine (``apply.HostOps``/``CoordinatorOps``).

Host: generated files are written directly under ``/var/lib/labgrid`` (owned by the agent's
user); systemd units are driven with ``sudo -n systemctl <verb> labgrid-exporter...`` and the
host's hand-written exporter file is replaced through ``sudo -n /usr/local/sbin/adi-lg-hand-file
<path>`` with the text on stdin. Those two forms are exactly what the agent's sudoers rule
allows, so the argv never gains options.

Secrets: the texts written hold unredacted values. Nothing here logs or raises with a text,
a command's output or an exception message: only fixed phrases, unit names and return codes.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path

from adi_lg_plugins.hw_ci import coordinator
from adi_lg_plugins.hw_ci.coordinator import match_pattern

log = logging.getLogger(__name__)

LABGRID_DIR = "/var/lib/labgrid"
HAND_HELPER = "/usr/local/sbin/adi-lg-hand-file"
LOCK_NAME = "agent.lock"  # in the base dir: one apply step at a time on this host
UNIT_PREFIX = "labgrid-exporter"
VERBS = ("enable", "disable", "start", "stop", "restart")
COMMAND_TIMEOUT = 120.0

Runner = Callable[..., subprocess.CompletedProcess]


class SystemHostOps:
    """:class:`adi_lg_plugins.agent.apply.HostOps` on this host.

    ``root`` prefixes every path touched (tests use a temp tree, as ``find_deployed`` does);
    paths given and taken stay host paths. ``runner`` is ``subprocess.run``; ``clock`` is
    ``time.monotonic`` (CLOCK_MONOTONIC, the clock of systemd's ``*TimestampMonotonic``).
    """

    def __init__(
        self,
        root: str = "",
        *,
        base_dir: str = LABGRID_DIR,
        helper: str = HAND_HELPER,
        lock_name: str = LOCK_NAME,
        runner: Runner = subprocess.run,
        clock: Callable[[], float] = time.monotonic,
        timeout: float = COMMAND_TIMEOUT,
    ):
        self.root = root.rstrip("/")
        self.base_dir = base_dir.rstrip("/")
        self.helper = helper
        self.lock_name = lock_name
        self.runner = runner
        self.clock = clock
        self.timeout = timeout
        # unit -> CLOCK_MONOTONIC microseconds just before this run started or restarted it
        self._restarted: dict[str, int] = {}

    # --- files ---------------------------------------------------------------------------

    def _local(self, path: str) -> Path:
        return Path(self.root + path)

    def _own(self, path: str) -> Path:
        """``path`` on the host, refused unless it is a file directly in the base dir."""
        norm = os.path.normpath(path)
        if os.path.dirname(norm) != self.base_dir or norm != path:
            raise PermissionError(f"the agent writes only files in {self.base_dir}")
        return self._local(norm)

    def read(self, path: str) -> str | None:
        try:
            return self._local(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def write_atomic(self, path: str, text: str) -> None:
        """Temp file + rename in the same directory; mode 0600 (unredacted secrets)."""
        target = self._own(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def move(self, src: str, dst: str) -> None:
        os.rename(self._own(src), self._own(dst))  # FileNotFoundError when src is missing

    @contextlib.contextmanager
    def apply_lock(self):
        """Hold ``<base dir>/agent.lock`` (non-blocking ``flock``); yields False when busy."""
        path = self._local(f"{self.base_dir}/{self.lock_name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # --- systemd -------------------------------------------------------------------------

    def _run(self, argv: list[str], text_in: str | None = None) -> subprocess.CompletedProcess:
        return self.runner(
            argv,
            input=text_in,
            capture_output=True,
            text=True,
            timeout=self.timeout,
            check=False,
        )

    def systemctl(self, action: str, unit: str) -> bool:
        """``sudo -n systemctl <action> <unit>``; True when it exited 0."""
        if (
            action not in VERBS
            or not unit.startswith(UNIT_PREFIX)
            or any(c in unit for c in "/*?[\\")
        ):
            raise ValueError("the agent only enables, starts, stops and disables exporter units")
        if action in ("start", "restart"):
            self._restarted[unit] = int(self.clock() * 1_000_000)
        try:
            r = self._run(["sudo", "-n", "systemctl", action, unit])
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("systemctl %s %s failed (%s)", action, unit, type(e).__name__)
            return False
        if r.returncode != 0:
            log.warning("systemctl %s %s exited %d", action, unit, r.returncode)
        return r.returncode == 0

    def unit_active(self, unit: str) -> bool:
        try:
            r = self._run(["systemctl", "is-active", unit])
        except (OSError, subprocess.SubprocessError):
            return False
        lines = (r.stdout or "").strip().splitlines()
        return bool(lines) and lines[0].strip() in ("active", "reloading", "refreshing")

    def active_since_restart(self, unit: str | None) -> bool:
        """Whether ``unit`` has been active since this run (re)started it.

        True for a unit this run did not start. Otherwise the unit must be active and its
        ``ActiveEnterTimestampMonotonic`` later than the start call, so resources registered
        by the process that ran before do not count.
        """
        if unit is None or unit not in self._restarted:
            return True
        if not self.unit_active(unit):
            return False
        try:
            r = self._run(
                ["systemctl", "show", "-p", "ActiveEnterTimestampMonotonic", "--value", unit]
            )
            entered = int((r.stdout or "0").strip() or "0")
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        return entered > self._restarted[unit]

    def write_hand_file(self, path: str, text: str) -> None:
        """Replace the host's hand-written exporter file through the sudo helper."""
        try:
            r = self._run(["sudo", "-n", self.helper, path], text_in=text)
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError(f"hand file helper failed ({type(e).__name__})") from None
        if r.returncode != 0:
            raise RuntimeError(f"hand file helper exited {r.returncode}")

    def restart_host_exporter(self, unit: str) -> bool:
        return self.systemctl("enable", unit) and self.systemctl("restart", unit)

    def stop_host_exporter(self, unit: str) -> bool:
        stopped = self.systemctl("stop", unit)
        disabled = self.systemctl("disable", unit)
        return stopped and disabled


class RestCoordinatorOps:
    """:class:`adi_lg_plugins.agent.apply.CoordinatorOps` over the coordinator's REST API.

    ``cookie`` is the session of the agent's coordinator user (``coordinator.login``), so the
    API records that user as the holder of what it acquires. ``fresh(exporter pattern)`` says
    whether the units serving that exporter have been active since this run restarted them.
    """

    def __init__(
        self,
        api: str,
        cookie: str,
        *,
        fresh: Callable[[str], bool] = lambda exporter: True,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        poll: float = 2.0,
    ):
        self.api = api
        self.cookie = cookie
        self.fresh = fresh
        self.sleep = sleep
        self.clock = clock
        self.poll = poll

    def get_place(self, name: str) -> dict | None:
        return coordinator.get_place(self.api, name)

    def acquire(self, name: str) -> bool:
        return coordinator.acquire_place(self.api, self.cookie, name)

    def release(self, name: str) -> None:
        coordinator.release_place(self.api, self.cookie, name)

    def create_place(self, name: str) -> None:
        coordinator.create_place(self.api, self.cookie, name)

    def set_matches(self, name: str, patterns: list[str]) -> None:
        """Make ``patterns`` the place's only matches: add the missing, then delete the rest."""
        place = coordinator.get_place(self.api, name)
        if place is None:
            raise RuntimeError("place does not exist")
        current = [(match_pattern(m), m.get("rename") or None) for m in place.get("matches") or []]
        plain = {p for p, rename in current if rename is None}
        for pattern in patterns:
            if pattern not in plain:
                coordinator.add_match(self.api, self.cookie, name, pattern)
        for pattern, rename in current:
            if rename is not None or pattern not in patterns:
                coordinator.delete_match(self.api, self.cookie, name, pattern, rename)

    def set_tags(self, name: str, tags: dict) -> None:
        """Make the place's tags exactly ``tags`` (labgrid merges; an empty value deletes)."""
        place = coordinator.get_place(self.api, name)
        if place is None:
            raise RuntimeError("place does not exist")
        current = place.get("tags") or {}
        send = {k: "" for k in current if k not in tags}
        send.update({str(k): str(v) for k, v in tags.items()})
        if send and send != current:
            coordinator.set_place_tags(self.api, self.cookie, name, send)

    def _listed(self, exporter: str, group: str) -> bool:
        try:
            resources = coordinator.list_resources(self.api)
        except Exception as e:  # noqa: BLE001 - a failed read is "not yet"; type name only
            log.info("coordinator resources unavailable (%s); retrying", type(e).__name__)
            return False
        ours = [
            r
            for r in resources or []
            if fnmatchcase(str(r.get("exporter")), exporter)
            and fnmatchcase(str(r.get("group")), group)
        ]
        return bool(ours) and all(r.get("avail") for r in ours)

    def resources_ready(self, exporter: str, group: str, timeout: float) -> bool:
        """Poll until every resource of ``exporter``/``group`` is listed and available.

        Only once the units serving ``exporter`` have been active since their restart (R14):
        resources the previous process registered do not count. False after ``timeout``.
        """
        deadline = self.clock() + timeout
        while True:
            if self.fresh(exporter) and self._listed(exporter, group):
                return True
            if self.clock() >= deadline:
                return False
            self.sleep(self.poll)
