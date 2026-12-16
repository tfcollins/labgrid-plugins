"""ADI labgrid drivers.

Importing this subpackage imports every driver module so that the
``@target_factory.reg_driver`` decorators run and the drivers register
with labgrid. This is what makes ``import adi_lg_plugins`` (or a labgrid
``imports: [adi_lg_plugins]`` config key) enough to use these drivers by
name — replacing the entry-point auto-discovery that only existed in the
old labgrid fork.

Each import is guarded: a driver whose optional/system dependency is
missing on this host (e.g. ``pysnmp``, ``pyvesync``, ``usbsdmux``) logs a
warning and is skipped rather than breaking the whole import.
"""

from __future__ import annotations

import importlib
import logging

from labgrid.factory import target_factory

logger = logging.getLogger(__name__)

_MODULES = (
    "apcpowerdriver",
    "cloudsmithdldriver",
    "cyberpowerdriver",
    "homeassistantdriver",
    "kasadriver",
    "scpidriver",
    "kuiperdldriver",
    "massstoragedriver",
    "openfpgaloaderdriver",
    "shelldriver",
    "softwareinstaller",
    "tftpserverdriver",
    "tickfpgamanagerdriver",
    "tickmoduledriver",
    "tickoverlaydriver",
    "vesyncdriver",
    "xilinxjtagdriver",
)

for _m in _MODULES:
    try:
        importlib.import_module(f"{__name__}.{_m}")
    except Exception as exc:  # noqa: BLE001 - optional deps may be absent
        logger.warning("adi_lg_plugins: driver %r not registered (%s)", _m, exc)

_ofl = target_factory.drivers.get("OpenFPGALoaderDriver")
if _ofl is not None and not _ofl.__module__.startswith("adi_lg_plugins."):
    # labgrid >= 26.1 ships its own driver of this name; it ignores the ADI arguments
    # (cable, usb_serial, fpga_part, allow_flash) and would program through any USBDebugger.
    logger.error(
        "adi_lg_plugins: OpenFPGALoaderDriver resolves to %s, not the ADI driver; "
        "env files using it will not get the ADI driver",
        _ofl.__module__,
    )
