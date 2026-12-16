"""Guards the upstream-labgrid plugin-registration contract.

Upstream labgrid has no entry-point plugin auto-discovery, so this package
registers its drivers/resources/strategies two ways, both exercised here:

1. ``import adi_lg_plugins`` runs every submodule's ``@reg_driver`` /
   ``@reg_resource`` decorator.
2. A labgrid env YAML with ``imports: [adi_lg_plugins]`` triggers the same
   registration via ``Environment`` (labgrid ``config.get_imports()``).

If either breaks, ADI components stop resolving by name in configs.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

_DRIVERS = [
    "KuiperDLDriver",
    "CloudsmithDLDriver",
    "ADIShellDriver",
    "MassStorageDriver",
    "OpenFPGALoaderDriver",
    "TFTPServerDriver",
    "KasaPowerDriver",
    "ScpiPowerDriver",
    "BootFPGASoC",
    "BootFPGASoCSSH",
    "BootTickFPGASSH",
    "BootFPGASoCTFTP",
    "BootFabric",
    "BootNoOSJTAG",
    "BootOpenFPGALoader",
    "BootRPI",
    "BootSelMap",
    "BootVPK180",
    "BootVersalJTAG",
    "BootZynq7000JTAGRecovery",
    "BootZynqMPJTAG",
    "ReflashVPK180SD",
    "SoftwareProvisioningStrategy",
]
_RESOURCES = [
    "KuiperRelease",
    "CloudsmithRelease",
    "TFTPServerResource",
    "XilinxDeviceJTAG",
    "KasaOutlet",
    "ScpiPowerSupply",
]


def test_import_registers_all_components():
    from labgrid.factory import target_factory

    import adi_lg_plugins  # noqa: F401

    try:
        import kasa  # noqa: F401

        has_kasa = True
    except ImportError:
        has_kasa = False

    expected_drivers = [n for n in _DRIVERS if has_kasa or n != "KasaPowerDriver"]
    expected_resources = [n for n in _RESOURCES if has_kasa or n != "KasaOutlet"]

    missing_d = [n for n in expected_drivers if n not in target_factory.drivers]
    missing_r = [n for n in expected_resources if n not in target_factory.resources]
    assert not missing_d, f"unregistered drivers/strategies: {missing_d}"
    assert not missing_r, f"unregistered resources: {missing_r}"


def test_registered_names_resolve_to_adi_classes():
    """Each ADI name maps to the ADI class, not a same-named labgrid builtin.

    labgrid 26.1 added its own OpenFPGALoaderDriver; env files, templates and the
    BootOpenFPGALoader strategy mean this package's driver by that name.
    """
    from labgrid.factory import target_factory

    import adi_lg_plugins  # noqa: F401

    names = [n for n in _DRIVERS if n in target_factory.drivers]
    names += [n for n in _RESOURCES if n in target_factory.resources]
    wrong = {
        n: target_factory.class_from_string(n).__module__
        for n in names
        if not target_factory.class_from_string(n).__module__.startswith("adi_lg_plugins.")
    }
    assert not wrong, f"names resolving to non-ADI classes: {wrong}"
    assert all(
        target_factory.drivers[n] is target_factory.class_from_string(n)
        for n in names
        if n in target_factory.drivers
    )


def test_never_retry_shim_importable():
    # Fork-only decorator must be shimmed locally (not from labgrid).
    from adi_lg_plugins.strategies._compat import never_retry

    assert callable(never_retry)


def test_registry_import_does_not_require_libiio():
    """BootSelMap registers even on hosts where the libiio extension cannot load."""
    code = textwrap.dedent(
        """
        import builtins
        original_import = builtins.__import__

        def without_iio(name, *args, **kwargs):
            if name == "iio":
                raise ImportError("simulated unavailable libiio")
            return original_import(name, *args, **kwargs)

        builtins.__import__ = without_iio
        import adi_lg_plugins
        from labgrid.factory import target_factory
        assert "BootSelMap" in target_factory.drivers
        """
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_imports_key_registers_via_environment(tmp_path):
    """A bare Environment honoring `imports:` registers ADI components."""
    from labgrid import Environment
    from labgrid.factory import target_factory

    cfg = tmp_path / "env.yaml"
    cfg.write_text(
        textwrap.dedent(
            """\
            imports:
              - adi_lg_plugins
            targets:
              main:
                drivers: {}
            """
        )
    )
    Environment(str(cfg))  # __attrs_post_init__ runs config.get_imports()
    assert "KuiperDLDriver" in target_factory.drivers
    assert "CloudsmithRelease" in target_factory.resources
