import copy
import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from adi_lg_plugins.agent import cli as agent_cli
from adi_lg_plugins.agent import cycle
from adi_lg_plugins.agent.clients import NetBoxError, NetBoxUnavailable
from adi_lg_plugins.tools.netbox.discover import HostHardware

HERE = Path(__file__).parent
CONFIGS = HERE.parents[1] / "exporter_configs"
SPEC = json.loads((HERE / "board_spec_v1.json").read_text())


class FakeClient:
    def __init__(self, specs=None, error=None):
        self.specs, self.error = specs or {}, error

    def spec(self, name):
        if self.error:
            raise self.error
        return copy.deepcopy(self.specs.get(name))


@pytest.fixture
def env(monkeypatch):
    for k, v in {
        "NETBOX_URL": "http://nb",
        "NETBOX_TOKEN": "sekrit-token",
        "LG_COORDINATOR": "coord:20408",
        "AGENT_HOST": "lablp",
        "LG_EXPORTER_CONFIGS": str(CONFIGS),
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(agent_cli, "discover_local", lambda root="": HostHardware())
    fake = FakeClient({"mini2": SPEC})
    monkeypatch.setattr(cycle, "make_client", lambda cfg: fake)
    return fake


def _render(*args):
    return CliRunner().invoke(agent_cli.agent_group, ["render", *args])


def test_render_prints_yaml_with_env_placeholders(env):
    result = _render("mini2")
    assert result.exit_code == 0, result.output
    assert "{{ env[" in result.output
    assert "<redacted>" not in result.output
    assert "sekrit-token" not in result.output
    yaml_part = "\n".join(ln for ln in result.output.splitlines() if not ln.startswith("# "))
    groups = yaml.safe_load(yaml_part)
    ha = groups["ZCU102_AD9081"]["HomeAssistantOutlet"]
    assert ha["token"] == '{{ env["HOMEASSISTANT_TOKEN"] }}'
    assert ha["entity_id"] == "switch.lab_outlet_4"
    assert "# needs env: HOMEASSISTANT_URL, HOMEASSISTANT_TOKEN" in result.output


def test_render_place_commands(env, monkeypatch):
    monkeypatch.setattr(agent_cli.socket, "gethostname", lambda: "lablp.local")
    result = _render("mini2", "--place-commands")
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert all(ln.startswith("labgrid-client -p mini2 ") for ln in lines)  # only commands
    assert "{{" not in result.output and "needs env" not in result.output
    assert "labgrid-client -p mini2 create" in lines
    assert "labgrid-client -p mini2 add-match 'lablp.local/ZCU102_AD9081/*'" in lines
    tags = next(ln for ln in lines if " set-tags " in ln)
    assert "carrier=zcu102" in tags and "daughter-board=ad9081" in tags
    assert "sekrit-token" not in result.output


def test_render_place_commands_exporter_option_and_quoting(env):
    env.specs["mini2"]["tags"]["board-location"] = "back room; rm -rf /"
    result = _render("mini2", "--place-commands", "--exporter", "bq")
    assert result.exit_code == 0, result.output
    assert "add-match 'bq/ZCU102_AD9081/*'" in result.output
    assert "'board-location=back room; rm -rf /'" in result.output


def test_render_unknown_board_exits_1(env):
    result = _render("nope")
    assert result.exit_code == 1
    assert result.output.strip() == "NetBox has no device named nope"


@pytest.mark.parametrize(
    "error",
    [NetBoxUnavailable("down"), NetBoxError(403, "refused"), RuntimeError("bad sekrit-token")],
)
def test_render_netbox_errors_one_line(env, error):
    env.error = error
    result = _render("mini2")
    assert result.exit_code == 1
    assert len(result.output.strip().splitlines()) == 1
    assert "Traceback" not in result.output


def test_render_error_exits_1(env):
    env.specs["mini2"]["setup"] = None
    result = _render("mini2")
    assert result.exit_code == 1
    assert result.output.strip() == "cannot render mini2: board has no setup"
