"""reg_driver_over_labgrid: an ADI driver may take over a same-named labgrid builtin only."""

from __future__ import annotations

import pytest
from labgrid.exceptions import RegistrationError
from labgrid.factory import TargetFactory

from adi_lg_plugins._registry import reg_driver_over_labgrid


def _cls(name: str, module: str) -> type:
    return type(name, (), {"__module__": module})


def test_free_name_registers_normally():
    factory = TargetFactory()
    ours = _cls("SomeDriver", "adi_lg_plugins.drivers.some")
    assert reg_driver_over_labgrid(ours, factory=factory) is ours
    assert factory.drivers["SomeDriver"] is ours
    assert factory.class_from_string("SomeDriver") is ours


def test_takes_over_a_labgrid_builtin_of_the_same_name():
    factory = TargetFactory()
    builtin = factory.reg_driver(
        _cls("OpenFPGALoaderDriver", "labgrid.driver.openfpgaloaderdriver")
    )
    ours = _cls("OpenFPGALoaderDriver", "adi_lg_plugins.drivers.openfpgaloaderdriver")
    reg_driver_over_labgrid(ours, factory=factory)
    assert factory.drivers["OpenFPGALoaderDriver"] is ours
    assert factory.class_from_string("OpenFPGALoaderDriver") is ours
    assert builtin is not ours


def test_any_other_duplicate_still_raises():
    factory = TargetFactory()
    factory.reg_driver(_cls("OpenFPGALoaderDriver", "some_other_plugin.drivers"))
    ours = _cls("OpenFPGALoaderDriver", "adi_lg_plugins.drivers.openfpgaloaderdriver")
    with pytest.raises(RegistrationError):
        reg_driver_over_labgrid(ours, factory=factory)


def test_takeover_records_base_classes_like_reg_driver():
    factory = TargetFactory()
    factory.reg_driver(_cls("OpenFPGALoaderDriver", "labgrid.driver.openfpgaloaderdriver"))
    mixin = _cls("RemoteExecMixin", "adi_lg_plugins.drivers._remote")
    ours = type(
        "OpenFPGALoaderDriver",
        (mixin,),
        {"__module__": "adi_lg_plugins.drivers.openfpgaloaderdriver"},
    )
    reg_driver_over_labgrid(ours, factory=factory)
    assert factory.class_from_string("RemoteExecMixin") is mixin


def test_registering_our_own_class_twice_raises():
    factory = TargetFactory()
    ours = _cls("OpenFPGALoaderDriver", "adi_lg_plugins.drivers.openfpgaloaderdriver")
    reg_driver_over_labgrid(ours, factory=factory)
    with pytest.raises(RegistrationError):
        reg_driver_over_labgrid(ours, factory=factory)


def test_a_labgrid_resource_of_the_same_name_is_not_taken_over():
    factory = TargetFactory()
    factory.reg_resource(_cls("SomeThing", "labgrid.resource.something"))
    with pytest.raises(RegistrationError):
        reg_driver_over_labgrid(_cls("SomeThing", "adi_lg_plugins.drivers.x"), factory=factory)
