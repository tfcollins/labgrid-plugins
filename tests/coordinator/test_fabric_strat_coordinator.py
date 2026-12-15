"""BootFabric strategy exercised against a vcu118 remote place (LG_PLACE, default nuc).

Shared session / exporter / target plumbing is in conftest.py.
"""

from __future__ import annotations

import os

import pytest
from conftest import assert_bindings_populated, assert_linux_uname

pytestmark = pytest.mark.hardware


@pytest.fixture(scope="module")
def hw_target(hw_targets):
    # CI sets LG_PLACE to the vcu118-tagged place it is testing.
    place = os.environ.get("LG_PLACE", "nuc")
    if place not in hw_targets:
        pytest.skip(f"{place} place not available in this session")
    return hw_targets[place]


@pytest.fixture(scope="module")
def boot_strategy(hw_target):
    return hw_target.get_driver("BootFabric")


def test_strategy_resolves(boot_strategy):
    """BootFabric has its required resource bindings."""
    assert_bindings_populated(boot_strategy, ("jtag",))


def test_boot_to_shell_runs_uname(hw_target, in_shell):
    """Full Fabric boot (via JTAG bitstream + kernel) reaches Linux shell."""
    assert_linux_uname(hw_target)
