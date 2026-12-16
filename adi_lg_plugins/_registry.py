"""Driver registration that may take over a same-named labgrid builtin.

labgrid 26.1 added its own ``OpenFPGALoaderDriver`` (binds ``AlteraUSBBlaster`` /
``USBDebugger``, takes ``image``/``board``/``frequency``). This package has shipped a
different driver under that name since before, and env files, templates and the
``BootOpenFPGALoader`` strategy mean it. labgrid's ``reg_driver`` refuses a second class
of the same name, so plain registration would leave labgrid's driver in place and ADI
envs would fail to build theirs.
"""

from __future__ import annotations

from labgrid.factory import TargetFactory, target_factory

_LABGRID_PREFIX = "labgrid."


def reg_driver_over_labgrid(cls: type, *, factory: TargetFactory = target_factory) -> type:
    """Register ``cls``; if labgrid itself already registered that name, take it over.

    Any other duplicate (another plugin, or this package twice) still raises
    ``RegistrationError``, as ``reg_driver`` does.
    """
    name = cls.__name__
    existing = factory.all_classes.get(name)
    if (
        existing is None
        or factory.drivers.get(name) is not existing  # a resource, protocol or base class
        or not existing.__module__.startswith(_LABGRID_PREFIX)
    ):
        return factory.reg_driver(cls)
    factory.drivers[name] = cls
    factory.all_classes[name] = cls
    for base in cls.__mro__[1:]:  # what reg_driver records for the bases
        factory.all_classes.setdefault(base.__name__, base)
    return cls
