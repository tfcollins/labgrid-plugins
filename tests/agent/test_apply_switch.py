"""The switch (hand file -> per-board exporter) and Stop managing (back), with fakes only."""

import json
import logging

import pytest
import yaml

from adi_lg_plugins.agent import apply
from adi_lg_plugins.agent.deployed import DeployedConfig
from adi_lg_plugins.agent.render import expected_tags

from .test_apply import GOLDEN, NOW, FakeCoord, FakeHost, make_body

BOARD = "b"
GEN = "/var/lib/labgrid/b.yaml"
GEN_UNIT = "labgrid-exporter@b.service"
HANDMADE = "/var/lib/labgrid/b.handmade.yaml"
HANDMADE_FAILED = HANDMADE + ".failed"
HANDMADE_REVERTED = HANDMADE + ".reverted"
STOPPED = "/var/lib/labgrid/b.yaml.stopped"
HAND = "/etc/labgrid/exporter.yaml"
HAND_UNIT = "labgrid-exporter.service"
HOST_EXPORTER = "lablp"
DUT_MATCH = "dut-b/ZCU102_AD9081/*"

B_GROUP = """\
tlab:
  location: bench 2
  RawSerialPort:
    port: /dev/serial/by-id/usb-b-if00
    speed: 115200
  NetworkService:
    address: 10.0.0.157
    username: root
    password: '{{ env["LG_B_PASSWORD"] }}'
"""
VPK_GROUP = """\
vpk180:
  RawSerialPort:
    port: /dev/serial/by-id/usb-vpk-if00
    speed: 115200
"""
SHARED_HAND = "## the host's boards\n" + B_GROUP + VPK_GROUP


def match(exporter, group):
    """A place match as the coordinator API returns it."""
    return {"exporter": exporter, "group": group, "cls": "*", "name": None}


def place(name, matches, acquired=None, tags=None):
    return {"name": name, "acquired": acquired, "matches": matches, "tags": tags or {}}


def hand_config(text=SHARED_HAND, active=True, unit=HAND_UNIT, exporter=HOST_EXPORTER):
    data = yaml.safe_load(text) or {}
    return DeployedConfig(HAND, exporter, {g: {} for g in data}, None, active, unit)


def single_host():
    host = FakeHost(files={HAND: B_GROUP}, active={HAND_UNIT: True})
    host.enabled[HAND_UNIT] = True
    coord = FakeCoord({BOARD: place(BOARD, [match(HOST_EXPORTER, "tlab")], tags={"x": "1"})})
    return host, coord


def shared_host():
    host = FakeHost(files={HAND: SHARED_HAND}, active={HAND_UNIT: True})
    host.enabled[HAND_UNIT] = True
    coord = FakeCoord(
        {
            BOARD: place(BOARD, [match(HOST_EXPORTER, "tlab")]),
            "vpk180": place("vpk180", [match(HOST_EXPORTER, "vpk180")]),
        }
    )
    return host, coord


def switch(spec, body, state, host, coord, hand=None, places=(BOARD,), groups=("tlab",)):
    hand = hand or hand_config(host.files.get(HAND) or "")
    return apply.switch_board(
        BOARD, spec, body,
        hand=hand, hand_groups=list(groups), places_on_hand=list(places),
        state=state, host=host, coord=coord, now=NOW,
    )  # fmt: skip


def revert(state, host, coord, places=(BOARD,), original_match=None):
    return apply.revert_board(
        BOARD,
        hand_path=HAND,
        hand_unit=HAND_UNIT,
        original_match=original_match,
        places_on_hand=list(places),
        state=state,
        host=host,
        coord=coord,
        now=NOW,
    )


@pytest.fixture
def spec():
    return json.loads(GOLDEN.read_text())


@pytest.fixture
def state(tmp_path):
    return apply.AgentState(tmp_path / "agent-state.json")


# --- switch ------------------------------------------------------------------------------------


def test_switch_single_board_host(spec, state, tmp_path):
    host, coord = single_host()
    body = make_body(spec)
    result = switch(spec, body, state, host, coord)
    assert result.status == "in_sync", result.message
    assert result.applied_hash == apply.body_hash(body)
    # the generated file is written and its own unit started
    assert apply.file_body(host.files[GEN]) == body
    assert ("systemctl", "enable", GEN_UNIT) in host.calls
    assert ("systemctl", "start", GEN_UNIT) in host.calls
    # the hand file has no group left: its unit is stopped and disabled, not restarted
    assert yaml.safe_load(host.files[HAND]) in (None, {})
    assert ("stop_host_exporter", HAND_UNIT) in host.calls
    assert ("restart_host_exporter", HAND_UNIT) not in host.calls
    assert host.active[HAND_UNIT] is False and host.enabled[HAND_UNIT] is False
    # the board's group is saved with the original match on its first line
    saved = host.files[HANDMADE]
    assert saved.splitlines()[0] == "# match: lablp/tlab/*"
    assert yaml.safe_load(saved) == yaml.safe_load(B_GROUP)
    # the place points at the new exporter, with the spec's tags
    assert coord.places[BOARD]["matches"] == [DUT_MATCH]
    assert coord.places[BOARD]["tags"] == expected_tags(spec)
    assert ("resources_ready", "dut-b", "ZCU102_AD9081", 60.0) in coord.calls
    assert coord.names()[-1] == "release"
    assert coord.places[BOARD]["acquired"] is None
    again = apply.AgentState.load(tmp_path / "agent-state.json")
    assert again.switched(BOARD) is True
    assert again.applied(BOARD) == apply.body_hash(body)


def test_switch_order_starts_board_exporter_before_editing_hand_file(spec, state):
    host, coord = single_host()
    switch(spec, make_body(spec), state, host, coord)
    order = [c[:2] for c in host.changes()]
    assert order.index(("write_atomic", HANDMADE)) < order.index(("write_atomic", GEN))
    assert order.index(("systemctl", "start")) < order.index(("write_hand_file", HAND))


def test_switch_shared_host_waits_for_all_places(spec, state):
    host, coord = shared_host()
    coord.places["vpk180"]["acquired"] = "ci/runner"
    result = switch(spec, make_body(spec), state, host, coord, places=(BOARD, "vpk180"))
    assert result.status == "pending"
    assert "vpk180" in result.message
    assert result.message == "waiting for vpk180 to be released"
    assert host.changes() == []
    assert "acquire" not in coord.names()
    assert state.switched(BOARD) is False


def test_switch_shared_host_restarts_hand_exporter(spec, state):
    host, coord = shared_host()
    body = make_body(spec)
    result = switch(spec, body, state, host, coord, places=(BOARD, "vpk180"))
    assert result.status == "in_sync", result.message
    # the vpk180 group stays, the board's goes; the hand exporter restarts, still enabled
    remaining = yaml.safe_load(host.files[HAND])
    assert list(remaining) == ["vpk180"]
    assert remaining == yaml.safe_load(VPK_GROUP)
    assert ("restart_host_exporter", HAND_UNIT) in host.calls
    assert ("stop_host_exporter", HAND_UNIT) not in host.calls
    assert host.active[HAND_UNIT] is True
    # both exporters' resources are waited for
    assert ("resources_ready", "dut-b", "ZCU102_AD9081", 60.0) in coord.calls
    assert ("resources_ready", HOST_EXPORTER, "vpk180", 60.0) in coord.calls
    # both places were held, and both are released
    assert [c for c in coord.calls if c[0] == "acquire"] == [
        ("acquire", BOARD),
        ("acquire", "vpk180"),
    ]
    assert {c[1] for c in coord.calls if c[0] == "release"} == {BOARD, "vpk180"}
    assert coord.places["vpk180"]["acquired"] is None
    assert coord.places["vpk180"]["matches"] == [match(HOST_EXPORTER, "vpk180")]
    assert coord.places[BOARD]["matches"] == [DUT_MATCH]
    assert state.switched(BOARD) is True


def test_switch_keeps_env_expressions_in_hand_file(spec, state):
    host, coord = shared_host()
    vpk = VPK_GROUP + "  NetworkService:\n    password: '{{ env[\"LG_VPK_PW\"] }}'\n"
    host.files[HAND] = B_GROUP + vpk
    switch(spec, make_body(spec), state, host, coord, places=(BOARD, "vpk180"))
    assert '{{ env["LG_VPK_PW"] }}' in host.files[HAND]
    assert yaml.safe_load(host.files[HAND])["vpk180"]["NetworkService"]["password"] == (
        '{{ env["LG_VPK_PW"] }}'
    )
    assert '{{ env["LG_B_PASSWORD"] }}' in host.files[HANDMADE]


def test_switch_new_exporter_not_ready_never_touches_the_hand_file(spec, state):
    """The new exporter's resources are waited for before the hand file is edited: when they
    never show up, the host exporter (and the shared host's other boards) is not restarted."""
    host, coord = shared_host()
    original = host.files[HAND]
    coord.not_ready.add(("dut-b", "ZCU102_AD9081"))  # the new exporter never shows up
    body = make_body(spec)
    result = switch(spec, body, state, host, coord, places=(BOARD, "vpk180"))
    assert result.status == "failed"
    assert "resources" in result.message
    assert result.applied_hash == ""
    assert host.files[HAND] == original
    assert not [c for c in host.calls if c[0] in ("write_hand_file", "restart_host_exporter")]
    assert host.active[HAND_UNIT] is True
    # the per-board unit is stopped and disabled, and the saved groups are set aside last
    assert host.changes()[-3:] == [
        ("systemctl", "stop", GEN_UNIT),
        ("systemctl", "disable", GEN_UNIT),
        ("move", HANDMADE, HANDMADE_FAILED),
    ]
    assert host.active[GEN_UNIT] is False
    # the match is what it was, and every place is released
    assert coord.places[BOARD]["matches"] == [match(HOST_EXPORTER, "tlab")]
    assert all(p["acquired"] is None for p in coord.places.values())
    assert state.switched(BOARD) is False
    assert state.failed(BOARD) == apply.body_hash(body)


def test_switch_waits_for_the_new_exporter_before_editing_the_hand_file(spec, state):
    host, coord = shared_host()
    real = coord.resources_ready

    def resources_ready(exporter, group, timeout):
        host.calls.append(("resources_ready", exporter, group))  # one timeline
        return real(exporter, group, timeout)

    coord.resources_ready = resources_ready
    result = switch(spec, make_body(spec), state, host, coord, places=(BOARD, "vpk180"))
    assert result.status == "in_sync", result.message
    order = [c[:2] for c in host.calls]
    assert order.index(("systemctl", "start")) < order.index(("resources_ready", "dut-b"))
    assert order.index(("resources_ready", "dut-b")) < order.index(("write_hand_file", HAND))
    assert order.index(("restart_host_exporter", HAND_UNIT)) < order.index(
        ("resources_ready", HOST_EXPORTER)
    )


def test_switch_read_error_before_any_change_is_pending_and_not_recorded(spec, state):
    host, coord = single_host()
    host.raise_on["unit_active"] = OSError("s3cret")
    body = make_body(spec)
    result = switch(spec, body, state, host, coord)
    assert (result.status, result.message) == ("pending", "reading the host failed (OSError)")
    assert host.changes() == []
    assert state.failed(BOARD) is None
    assert coord.names()[-1] == "release"
    host.raise_on.clear()
    assert switch(spec, body, state, host, coord).status == "in_sync"


def test_switch_place_without_match_fails_but_is_not_recorded(spec, state):
    host, coord = single_host()
    coord.places[BOARD]["matches"] = []
    body = make_body(spec)
    result = switch(spec, body, state, host, coord)
    assert (result.status, result.message) == ("failed", "place b has no match")
    assert host.changes() == []
    assert state.failed(BOARD) is None  # fixed by hand: tried again next run
    coord.places[BOARD]["matches"] = [match(HOST_EXPORTER, "tlab")]
    assert switch(spec, body, state, host, coord).status == "in_sync"


def test_switch_failure_after_match_restores_match_and_tags(spec, state):
    host, coord = single_host()
    original = host.files[HAND]
    coord.raise_on["set_tags"] = RuntimeError("password=s3cret")
    result = switch(spec, make_body(spec), state, host, coord)
    assert result.status == "failed"
    assert result.message.startswith("switch raised RuntimeError")
    assert "s3cret" not in result.message
    assert host.files[HAND] == original
    assert ("restart_host_exporter", HAND_UNIT) in host.calls  # it was stopped by the switch
    assert host.active[HAND_UNIT] is True
    assert ("set_matches", BOARD, ["lablp/tlab/*"]) in coord.calls
    assert coord.places[BOARD]["matches"] == ["lablp/tlab/*"]
    assert ("set_tags", BOARD, {"x": "1"}) in coord.calls  # tried, and its failure reported
    assert result.message.endswith("; restoring the tags raised RuntimeError")
    assert coord.names()[-1] == "release"


def test_switch_hand_exporter_not_back_fails_and_restores(spec, state):
    host, coord = shared_host()
    coord.not_ready.add((HOST_EXPORTER, "vpk180"))
    result = switch(spec, make_body(spec), state, host, coord, places=(BOARD, "vpk180"))
    assert result.status == "failed"
    assert "resources" in result.message
    assert host.files[HAND] == SHARED_HAND
    assert all(p["acquired"] is None for p in coord.places.values())


def test_switch_acquire_conflict_releases_what_it_held(spec, state):
    host, coord = shared_host()
    coord.refuse.add("vpk180")  # a CI job took it between the read and the acquire
    result = switch(spec, make_body(spec), state, host, coord, places=(BOARD, "vpk180"))
    assert result.status == "pending"
    assert result.message == "waiting for vpk180 to be released"
    assert host.changes() == []
    assert ("release", BOARD) in coord.calls
    assert ("release", "vpk180") not in coord.calls
    assert state.failed(BOARD) is None


def test_switch_holds_the_board_place_even_if_not_listed(spec, state):
    host, coord = shared_host()
    result = switch(spec, make_body(spec), state, host, coord, places=("vpk180",))
    assert result.status == "in_sync", result.message
    assert ("acquire", BOARD) in coord.calls


@pytest.mark.parametrize(
    "text, reason",
    [
        ("{% for i in range(2) %}\ng{{ i }}: {}\n{% endfor %}\n", "template statements"),
        ("# for i in range(2)\ntlab:\n  A: {cls: A}\n# endfor\n", "template statements"),
        ("- a list\n", "not plain YAML"),
        ("tlab: [unclosed\n", "not plain YAML"),
    ],
)
def test_switch_refuses_template_or_non_yaml_hand_file(spec, state, text, reason):
    host, coord = single_host()
    host.files[HAND] = text
    hand = DeployedConfig(HAND, HOST_EXPORTER, {"tlab": {}}, None, True, HAND_UNIT)
    result = switch(spec, make_body(spec), state, host, coord, hand=hand)
    assert result.status == "failed"
    assert reason in result.message
    assert host.changes() == []
    assert coord.calls == []


def test_switch_group_missing_from_hand_file_fails(spec, state):
    host, coord = single_host()
    result = switch(spec, make_body(spec), state, host, coord, groups=("other",))
    assert result.status == "failed"
    assert host.changes() == [] and coord.calls == []


def test_switch_stopped_hand_exporter_is_left_alone(spec, state):
    """A person stopped the host exporter: the board waits, nothing is started."""
    host, coord = single_host()
    host.active[HAND_UNIT] = False
    hand = hand_config(B_GROUP, active=False)
    result = switch(spec, make_body(spec), state, host, coord, hand=hand)
    assert result.status == "pending"
    assert "not running" in result.message
    assert host.changes() == [] and coord.calls == []


def test_switch_without_hand_unit_fails(spec, state):
    host, coord = single_host()
    result = switch(spec, make_body(spec), state, host, coord, hand=hand_config(B_GROUP, unit=None))
    assert result.status == "failed"
    assert host.changes() == [] and coord.calls == []


def test_switch_user_unit_hand_exporter_is_not_switched(spec, state):
    """R13: a hand exporter run by a systemd user unit (mini2) is never switched."""
    host, coord = single_host()
    data = yaml.safe_load(B_GROUP)
    hand = DeployedConfig(
        HAND, HOST_EXPORTER, {g: {} for g in data}, None, True, "lg-mini2.service", True
    )
    result = switch(spec, make_body(spec), state, host, coord, hand=hand)
    assert (result.status, result.message) == ("failed", "hand exporter runs as a user unit")
    assert host.changes() == [] and coord.calls == []
    assert state.boards == {}


def test_switch_failed_hash_is_not_retried(spec, state):
    host, coord = single_host()
    body = make_body(spec)
    state.record_failed(BOARD, apply.body_hash(body))
    result = switch(spec, body, state, host, coord)
    assert result.status == "failed"
    assert host.changes() == [] and coord.calls == []


def test_switch_logs_no_values(spec, state, caplog):
    caplog.set_level(logging.DEBUG, logger="adi_lg_plugins")
    host, coord = single_host()
    coord.raise_on["set_matches"] = RuntimeError("10.0.0.157 s3cret")
    switch(spec, make_body(spec, password="s3cret"), state, host, coord)
    assert "s3cret" not in caplog.text
    assert "10.0.0.157" not in caplog.text
    assert "usb-b-if00" not in caplog.text


# --- revert (Stop managing) --------------------------------------------------------------------


def switched(spec, state, shared=False):
    host, coord = shared_host() if shared else single_host()
    places = (BOARD, "vpk180") if shared else (BOARD,)
    result = switch(spec, make_body(spec), state, host, coord, places=places)
    assert result.status == "in_sync", result.message
    host.calls.clear()
    coord.calls.clear()
    return host, coord, places


def test_revert_restores_hand_group_and_match(spec, state, tmp_path):
    host, coord, places = switched(spec, state)
    generated = host.files[GEN]
    result = revert(state, host, coord, places=places)
    assert result.status == "not_managed", result.message
    # the board's group is back in the hand file, and the host exporter runs again
    assert yaml.safe_load(host.files[HAND]) == yaml.safe_load(B_GROUP)
    assert ("restart_host_exporter", HAND_UNIT) in host.calls
    assert host.active[HAND_UNIT] is True and host.enabled[HAND_UNIT] is True
    # the per-board unit is stopped and disabled, its file kept as .stopped
    assert ("systemctl", "stop", GEN_UNIT) in host.calls
    assert ("systemctl", "disable", GEN_UNIT) in host.calls
    assert GEN not in host.files
    assert host.files[STOPPED] == generated
    # the original match is back, from the saved file's comment line
    assert coord.places[BOARD]["matches"] == ["lablp/tlab/*"]
    assert ("resources_ready", HOST_EXPORTER, "tlab", 60.0) in coord.calls
    assert coord.names()[-1] == "release"
    assert coord.places[BOARD]["acquired"] is None
    assert BOARD not in apply.AgentState.load(tmp_path / "agent-state.json").boards


def test_revert_shared_host_keeps_other_group(spec, state):
    host, coord, places = switched(spec, state, shared=True)
    result = revert(state, host, coord, places=places)
    assert result.status == "not_managed", result.message
    assert yaml.safe_load(host.files[HAND]) == yaml.safe_load(B_GROUP + VPK_GROUP)
    assert '{{ env["LG_B_PASSWORD"] }}' in host.files[HAND]
    assert coord.places["vpk180"]["matches"] == [match(HOST_EXPORTER, "vpk180")]
    assert {c[1] for c in coord.calls if c[0] == "release"} == {BOARD, "vpk180"}


def test_revert_wizard_board_keeps_running(state):
    """No saved hand config: Stop managing only stops updates; nothing is stopped."""
    host = FakeHost(files={GEN: "generated"}, active={GEN_UNIT: True})
    coord = FakeCoord({BOARD: place(BOARD, [DUT_MATCH])})
    state.record_applied(BOARD, "sha256:aa")
    result = revert(state, host, coord)
    assert result.status == "not_managed"
    assert host.changes() == []
    assert host.active[GEN_UNIT] is True
    assert host.files[GEN] == "generated"
    assert coord.calls == []
    assert BOARD not in state.boards


def test_revert_waits_for_all_places(spec, state):
    host, coord, places = switched(spec, state, shared=True)
    coord.places["vpk180"]["acquired"] = "ci/runner"
    result = revert(state, host, coord, places=places)
    assert result.status == "pending"
    assert result.message == "waiting for vpk180 to be released"
    assert host.changes() == []
    assert state.switched(BOARD) is True


def test_revert_failure_puts_switch_back(spec, state):
    host, coord, places = switched(spec, state)
    hand_before, gen_before = host.files[HAND], host.files[GEN]
    coord.not_ready.add((HOST_EXPORTER, "tlab"))
    result = revert(state, host, coord, places=places)
    assert result.status == "failed"
    assert "resources" in result.message
    assert host.files[HAND] == hand_before
    assert host.files[GEN] == gen_before and STOPPED not in host.files
    # the hand exporter was stopped before the revert, so it is stopped again, and only then
    # the board's own exporter starts again
    assert host.calls[-3:] == [
        ("stop_host_exporter", HAND_UNIT),
        ("systemctl", "enable", GEN_UNIT),
        ("systemctl", "start", GEN_UNIT),
    ]
    assert host.active[HAND_UNIT] is False
    assert host.active[GEN_UNIT] is True
    assert coord.places[BOARD]["matches"] == [DUT_MATCH]
    assert coord.places[BOARD]["acquired"] is None
    assert state.switched(BOARD) is True


def test_revert_uses_original_match_argument_without_comment(spec, state):
    host, coord, places = switched(spec, state)
    host.files[HANDMADE] = B_GROUP  # an older saved file without the match line
    result = revert(state, host, coord, places=places, original_match="lablp/tlab/*")
    assert result.status == "not_managed", result.message
    assert coord.places[BOARD]["matches"] == ["lablp/tlab/*"]


def test_revert_without_any_match_fails(spec, state):
    host, coord, places = switched(spec, state)
    host.files[HANDMADE] = B_GROUP
    result = revert(state, host, coord, places=places)
    assert result.status == "failed"
    assert host.changes() == []


def test_revert_stopped_shared_hand_exporter_is_left_alone(spec, state):
    """A person stopped the host exporter that still serves vpk180: Stop managing waits."""
    host, coord, places = switched(spec, state, shared=True)
    host.active[HAND_UNIT] = False
    result = revert(state, host, coord, places=places)
    assert result.status == "pending"
    assert result.message == "host exporter is not running"
    assert host.changes() == []
    assert coord.calls == []
    assert state.switched(BOARD) is True


def test_cleanly_undone_switch_sets_saved_groups_aside(spec, state):
    """After a clean undo, a later Stop managing must not put stale saved groups back."""
    host, coord = shared_host()
    coord.not_ready.add(("dut-b", "ZCU102_AD9081"))
    places = (BOARD, "vpk180")
    assert switch(spec, make_body(spec), state, host, coord, places=places).status == "failed"
    assert HANDMADE not in host.files
    assert yaml.safe_load(host.files[HANDMADE_FAILED]) == yaml.safe_load(B_GROUP)
    # a person edits the board's group by hand, then presses Stop managing
    edited = SHARED_HAND.replace("bench 2", "bench 3")
    host.files[HAND] = edited
    host.calls.clear()
    coord.calls.clear()
    result = revert(state, host, coord, places=places)
    assert result.status == "not_managed", result.message
    assert host.files[HAND] == edited  # untouched: nothing stale is put back
    assert host.changes() == [] and coord.calls == []


def test_failed_undo_keeps_saved_groups_for_revert(spec, state):
    """When the undo itself fails, the saved groups stay where revert_board looks for them."""
    host, coord = shared_host()
    host.host_exporter_ok = False  # neither the switch's nor the undo's restart works
    places = (BOARD, "vpk180")
    result = switch(spec, make_body(spec), state, host, coord, places=places)
    assert result.status == "failed"
    assert result.message.endswith("; host exporter did not restart")
    assert HANDMADE in host.files and HANDMADE_FAILED not in host.files
    host.host_exporter_ok = True
    host.calls.clear()
    result = revert(state, host, coord, places=places)
    assert result.status == "not_managed", result.message
    # the undo had put the hand file back, so revert only stops the board's unit
    assert host.files[HAND] == SHARED_HAND
    assert ("systemctl", "stop", GEN_UNIT) in host.calls
    assert coord.places[BOARD]["matches"] == ["lablp/tlab/*"]
    assert HANDMADE_REVERTED in host.files and HANDMADE not in host.files


def test_revert_sets_saved_groups_aside(spec, state):
    host, coord, places = switched(spec, state)
    saved = host.files[HANDMADE]
    assert revert(state, host, coord, places=places).status == "not_managed"
    assert HANDMADE not in host.files
    assert host.files[HANDMADE_REVERTED] == saved
    # a second Stop managing finds no saved groups: nothing changes, no place is acquired
    host.calls.clear()
    coord.calls.clear()
    assert revert(state, host, coord, places=places).status == "not_managed"
    assert host.changes() == [] and coord.calls == []


def test_revert_failure_after_setting_saved_groups_aside_puts_them_back(spec, state):
    host, coord, places = switched(spec, state)
    saved = host.files[HANDMADE]
    real = host.move

    def move(src, dst):
        if src == GEN:
            raise OSError("s3cret")
        return real(src, dst)

    host.move = move
    result = revert(state, host, coord, places=places)
    assert result.status == "failed"
    assert result.message.startswith("stop managing raised OSError")
    assert host.files[HANDMADE] == saved and HANDMADE_REVERTED not in host.files
    assert coord.places[BOARD]["matches"] == [DUT_MATCH]
    assert state.switched(BOARD) is True


def test_fake_move_of_missing_file_raises():
    with pytest.raises(FileNotFoundError):
        FakeHost().move("/nope", "/x")


def test_revert_when_saved_groups_vanish_midway(spec, state):
    """The saved file is gone by the time revert sets it aside: Stop managing still succeeds."""
    host, coord, places = switched(spec, state)
    real = coord.resources_ready

    def resources_ready(exporter, group, timeout):
        host.files.pop(HANDMADE, None)  # removed by someone while the exporter came back
        return real(exporter, group, timeout)

    coord.resources_ready = resources_ready
    result = revert(state, host, coord, places=places)
    assert result.status == "not_managed", result.message
    assert ("move", HANDMADE, HANDMADE_REVERTED) not in host.calls
    assert HANDMADE_REVERTED not in host.files
    assert STOPPED in host.files
    assert coord.places[BOARD]["matches"] == ["lablp/tlab/*"]


def test_revert_shared_host_waits_for_every_hand_group_before_release(spec, state):
    """After the hand exporter restarts, the other boards' places are held until their
    resources are back, not only the board's."""
    host, coord, places = switched(spec, state, shared=True)
    result = revert(state, host, coord, places=places)
    assert result.status == "not_managed", result.message
    waits = [c[1:3] for c in coord.calls if c[0] == "resources_ready"]
    assert waits == [(HOST_EXPORTER, "tlab"), (HOST_EXPORTER, "vpk180")]
    first_release = coord.names().index("release")
    assert max(i for i, c in enumerate(coord.calls) if c[0] == "resources_ready") < first_release


def test_revert_other_hand_group_not_back_puts_the_switch_back(spec, state):
    host, coord, places = switched(spec, state, shared=True)
    gen_before = host.files[GEN]
    coord.not_ready.add((HOST_EXPORTER, "vpk180"))
    result = revert(state, host, coord, places=places)
    assert result.status == "failed"
    assert "resources" in result.message
    assert host.files[GEN] == gen_before
    assert coord.places[BOARD]["matches"] == [DUT_MATCH]
    assert all(p["acquired"] is None for p in coord.places.values())
