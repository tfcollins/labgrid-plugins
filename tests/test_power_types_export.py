import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from adi_lg_plugins.hw_ci import power
from adi_lg_plugins.tools.cli import cli
from adi_lg_plugins.tools.netbox.cli import power_types_export

CONTRACT = Path(__file__).parent / "agent" / "power_types_v1.json"
CONTRACT_LABGRID = "26.0.1"  # the labgrid the contract was generated with


def _run(monkeypatch, contract_choices=True):
    contract = json.loads(CONTRACT.read_text())
    if contract_choices:
        # The contract was generated with labgrid 26.0.1; the dynamic list depends on the
        # installed version, so pin it to the contract's and test the rest exactly.
        lists = {
            f["param"]: f["choices"] for t in contract["types"] for f in t["fields"] if f["choices"]
        }
        monkeypatch.setattr(power, "choices_for", lambda name: lists["model"])
    result = CliRunner().invoke(cli, ["netbox", "power-types", "--json"])
    assert result.exit_code == 0, result.output
    return result.output, contract


def test_power_types_export_matches_contract(monkeypatch):
    out, contract = _run(monkeypatch)
    assert json.loads(out) == contract
    assert out == CONTRACT.read_text().rstrip("\n") + "\n"


def test_choices_are_resolved_lists_of_names():
    result = CliRunner().invoke(cli, ["netbox", "power-types", "--json"])
    data = json.loads(result.output)
    models = next(f for t in data["types"] for f in t["fields"] if f["param"] == "model")
    assert isinstance(models["choices"], list) and len(models["choices"]) > 5
    assert all(isinstance(c, str) and len(c) > 1 for c in models["choices"])
    assert models["choices"] == power.choices_for("network_power_models")
    assert "manual" not in {t["key"] for t in data["types"]}


def _labgrid_version():
    from importlib import metadata

    try:
        return metadata.version("labgrid")
    except metadata.PackageNotFoundError:
        return None


@pytest.mark.skipif(
    _labgrid_version() != CONTRACT_LABGRID,
    reason=f"contract was generated with labgrid {CONTRACT_LABGRID}",
)
def test_power_types_export_matches_contract_unpinned():
    result = CliRunner().invoke(cli, ["netbox", "power-types", "--json"])
    assert result.exit_code == 0, result.output
    assert result.output == CONTRACT.read_text().rstrip("\n") + "\n"


def test_fields_carry_their_scope_and_board_fields_are_left_out():
    data = power_types_export()
    for t in data["types"]:
        power_type = power.POWER_TYPES[t["key"]]
        assert {f["param"]: f["scope"] for f in t["fields"]} == {
            f.param: f.scope for f in power_type.fields if f.scope != "board"
        }
        outlet = [f["param"] for f in t["fields"] if f["scope"] == "outlet"]
        assert outlet == ([power_type.outlet_field.param] if power_type.outlet_field else [])
