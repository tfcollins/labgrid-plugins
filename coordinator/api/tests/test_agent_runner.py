"""The agent loop, with a scripted model: what it may do, what gets logged, what approval runs."""

from __future__ import annotations

import asyncio
import copy
import json

import pytest
import pytest_asyncio

from app.agent.context import AgentContext
from app.agent.llm import LLMError, LLMReply, ToolCall
from app.agent.runner import AgentRunner, ProposalStateError, ProposalUnavailable
from app.agent.store import AgentStore
from app.agent.tasks import TASKS, default_crons
from app.board_health.store import BoardHealthStore
from app.models import PlaceModel, ResourceModel
from app.places.hold_limits import PlaceHoldLimitStore
from app.places.store import PlaceAcquisitionStore
from app.recorder import Recorder

API_NAME = "web-dashboard"


class FakeClient:
    def __init__(self):
        self.connected = True
        self.places: dict[str, PlaceModel] = {}
        # An unrelated exporter is connected: the lab is not empty.
        self.resources = [
            ResourceModel(exporter="other", group="x", cls="NetworkService", name="ns", avail=True)
        ]

    def get_places(self):
        return [p.model_copy(deep=True) for p in self.places.values()]

    def get_place(self, name):
        place = self.places.get(name)
        return place.model_copy(deep=True) if place else None

    def get_resources(self, exporter_filter=None, cls_filter=None, avail_filter=None):
        return list(self.resources)

    async def get_reservations(self):
        return []

    async def delete_place(self, name):
        self.places.pop(name, None)

    async def release_place(self, name, fromuser=None):
        place = self.places.get(name)
        if place is not None and (not fromuser or place.acquired == fromuser):
            place.acquired = None
            place.acquired_at = None


class FakeLLM:
    """Plays back a script of replies; records every conversation it was sent."""

    model = "fake-model"
    is_configured = True

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[dict] = []

    async def chat(self, messages, tools=None):
        self.calls.append({"messages": copy.deepcopy(messages), "tools": tools})
        if not self.script:
            raise AssertionError("the model was asked more often than the script allows")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            step = await step()
        return step

    def tool_names(self, call_index=0):
        return [t["function"]["name"] for t in self.calls[call_index]["tools"]]


def say(text: str) -> LLMReply:
    return LLMReply(
        content=text,
        tool_calls=[],
        message={"role": "assistant", "content": text},
        prompt_tokens=10,
        completion_tokens=5,
    )


def call(name: str, args: dict, call_id: str = "c1") -> LLMReply:
    raw = {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }
    return LLMReply(
        content=None,
        tool_calls=[ToolCall(id=call_id, name=name, arguments=args)],
        message={"role": "assistant", "content": None, "tool_calls": [raw]},
        prompt_tokens=10,
        completion_tokens=5,
    )


def propose(action: str, args: dict, reason: str = "because") -> LLMReply:
    return call("propose_fix", {"action": action, "args": args, "reason": reason})


@pytest_asyncio.fixture
async def env(tmp_path):
    db = str(tmp_path / "h.db")
    recorder = Recorder(db)
    await recorder.start()
    health = BoardHealthStore(db)
    await health.initialize()
    store = AgentStore(db)
    await store.initialize()
    await store.ensure_tasks(default_crons())
    ctx = AgentContext(
        client=FakeClient(),
        recorder=recorder,
        place_store=PlaceAcquisitionStore(db),
        hold_limits=PlaceHoldLimitStore(db, fallback_default_seconds=28800),
        health_store=health,
        agent_store=store,
        api_name=API_NAME,
        recovery_upload_dir=str(tmp_path / "uploads"),
    )

    class Env:
        pass

    e = Env()
    e.ctx, e.store, e.recorder, e.runners = ctx, store, recorder, []

    def make(*script, **kw) -> AgentRunner:
        e.llm = FakeLLM(*script)
        runner = AgentRunner(store, e.llm, ctx, **kw)
        e.runners.append(runner)
        return runner

    async def run(runner, task_id="labgrid-config"):
        created = await store.create_run(task_id, trigger="manual", triggered_by="ann")
        await runner.execute(created.id)
        return await store.get_run(created.id)

    async def events(event_type):
        await recorder.stop()
        recorder._consumer_task = None
        return (await recorder.get_events(event_type=event_type))[0]

    e.make, e.run, e.events = make, run, events
    yield e
    for runner in e.runners:
        await runner.stop()
    await recorder.stop()


def kinds(entries):
    return [e.kind for e in entries]


# --- The loop ---


@pytest.mark.asyncio
async def test_a_run_reads_reports_and_finishes_with_the_models_summary(env):
    env.ctx.client.places["tron"] = PlaceModel(name="tron")
    runner = env.make(
        call("list_places", {}, "c1"),
        call(
            "report_finding",
            {"severity": "warning", "title": "tron has no matches", "detail": "x", "place": "tron"},
            "c2",
        ),
        say("One place has no matches."),
    )
    run = await env.run(runner)

    assert run.status == "succeeded"
    assert run.summary == "One place has no matches."
    assert run.model == "fake-model"
    assert run.steps == 3
    assert (run.prompt_tokens, run.completion_tokens) == (30, 15)
    assert run.findings == [
        {"severity": "warning", "title": "tron has no matches", "detail": "x", "place": "tron"}
    ]
    log = await env.store.get_log(run.id)
    assert kinds(log) == ["tool_call", "tool_result", "tool_call", "finding", "model"]

    # The model gets each tool answer back, tied to the call that asked for it.
    second = env.llm.calls[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-2]["tool_calls"][0]["id"] == "c1"
    assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "c1"
    assert "tron" in second[-1]["content"]
    assert second[0]["role"] == "system"


@pytest.mark.asyncio
async def test_markdown_markers_are_removed_from_the_summary(env):
    # The page shows the summary as plain text; local models add Markdown anyway.
    runner = env.make(
        say(
            "## Summary\n**Checked:** all places.\n- `board1` — match `ghost/x/*` selects 0.\n"
            "* __forgotten__ is unused.\nA glob like exp1/board1/* stays as it is."
        )
    )
    run = await env.run(runner)
    assert run.summary == (
        "Summary\nChecked: all places.\n- board1 — match ghost/x/* selects 0.\n"
        "- forgotten is unused.\nA glob like exp1/board1/* stays as it is."
    )


@pytest.mark.asyncio
async def test_the_model_is_told_the_task_and_only_its_actions(env):
    runner = env.make(say("nothing to do"))
    await env.run(runner, "dashboard-settings")
    system = env.llm.calls[0]["messages"][0]["content"]
    assert "hold limit" in system
    assert "clear_hold_limit_override" in system
    assert "delete_place_match" not in system  # not an action of this task
    assert set(env.llm.tool_names()) == set(TASKS["dashboard-settings"].tools)


@pytest.mark.asyncio
async def test_finished_run_is_written_to_the_event_log(env):
    runner = env.make(say("all good"))
    await env.run(runner)
    events = await env.events("agent_run_finished")
    assert len(events) == 1
    assert "labgrid-config" in events[0]["details"] and "succeeded" in events[0]["details"]
    assert events[0]["user"] == "ann"


@pytest.mark.asyncio
async def test_the_event_log_does_not_repeat_a_failed_runs_error(env):
    # The Event Log can be read without signing in; the error can name the
    # model endpoint or quote its answer. That belongs in the admin-only run log.
    runner = env.make(LLMError("cannot reach the model at http://llm.example.lan:8000/v1"))
    run = await env.run(runner)
    assert "llm.example.lan" in run.error_message
    [event] = await env.events("agent_run_finished")
    assert "failed" in event["details"] and f"run #{run.id}" in event["details"]
    assert "llm.example.lan" not in event["details"]


@pytest.mark.asyncio
async def test_a_tool_that_is_not_part_of_the_task_is_answered_with_an_error(env):
    runner = env.make(call("delete_everything", {}), say("ok"))
    run = await env.run(runner)
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert "not available" in answer["error"]
    assert run.status == "succeeded"


@pytest.mark.asyncio
async def test_malformed_tool_arguments_go_back_to_the_model_as_an_error(env):
    bad = LLMReply(
        content=None,
        tool_calls=[ToolCall(id="c1", name="get_place", arguments={}, error="not valid JSON")],
        message={"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
    )
    runner = env.make(bad, say("ok"))
    await env.run(runner)
    assert "not valid JSON" in env.llm.calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_a_finding_without_a_title_is_rejected(env):
    runner = env.make(call("report_finding", {"severity": "loud", "detail": "x"}), say("ok"))
    run = await env.run(runner)
    assert run.findings == []
    assert "error" in json.loads(env.llm.calls[1]["messages"][-1]["content"])


# --- Failing safely ---


@pytest.mark.asyncio
async def test_no_run_while_the_coordinator_is_disconnected(env):
    env.ctx.client.connected = False
    runner = env.make(say("should never be asked"))
    run = await env.run(runner)
    assert run.status == "failed"
    assert "not connected" in run.error_message
    assert env.llm.calls == []


@pytest.mark.asyncio
async def test_unreachable_model_fails_the_run_and_keeps_what_was_found(env):
    runner = env.make(
        call("report_finding", {"severity": "info", "title": "t", "detail": "d"}),
        LLMError("cannot reach the model at http://llm.example.lan"),
    )
    run = await env.run(runner)
    assert run.status == "failed"
    assert "cannot reach the model" in run.error_message
    assert len(run.findings) == 1
    assert kinds(await env.store.get_log(run.id))[-1] == "error"


@pytest.mark.asyncio
async def test_a_model_that_never_finishes_is_stopped_at_the_step_limit(env):
    runner = env.make(*[call("list_places", {}, f"c{i}") for i in range(5)], max_steps=3)
    run = await env.run(runner)
    assert run.status == "failed"
    assert "3 steps" in run.error_message
    assert len(env.llm.calls) == 3


@pytest.mark.asyncio
async def test_a_run_that_takes_too_long_is_stopped(env):
    async def hang():
        await asyncio.sleep(30)

    runner = env.make(hang, run_timeout=0.05)
    run = await env.run(runner)
    assert run.status == "failed"
    assert "longer than" in run.error_message


@pytest.mark.asyncio
async def test_an_internal_error_fails_the_run_instead_of_escaping(env):
    runner = env.make(RuntimeError("boom"))
    run = await env.run(runner)
    assert run.status == "failed"
    assert "boom" in run.error_message


@pytest.mark.asyncio
async def test_unknown_task_fails_the_run(env):
    runner = env.make()
    run = await env.run(runner, "no-such-task")
    assert run.status == "failed"
    assert "unknown task" in run.error_message


# --- Proposing fixes ---


@pytest.mark.asyncio
async def test_a_fix_that_needs_approval_is_queued_and_nothing_changes(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    runner = env.make(propose("delete_place", {"place": "old"}, "unused for months"), say("done"))
    run = await env.run(runner)

    assert "old" in env.ctx.client.places
    [proposal] = await env.store.list_proposals()
    assert proposal.status == "pending"
    assert proposal.action == "delete_place" and proposal.args == {"place": "old"}
    assert proposal.reason == "unused for months"
    assert proposal.title == "Delete place 'old'"
    assert proposal.risk == "approval"
    assert proposal.run_id == run.id
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert answer["status"] == "waiting for approval"
    assert "proposal" in kinds(await env.store.get_log(run.id))


@pytest.mark.asyncio
async def test_a_safe_fix_outside_the_cleanup_task_still_waits_for_approval(env):
    await env.ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    runner = env.make(propose("clear_hold_limit_override", {"place": "gone"}), say("done"))
    await env.run(runner, "dashboard-settings")
    assert await env.ctx.hold_limits.overrides() == {"gone": 3600}
    [proposal] = await env.store.list_proposals()
    assert proposal.status == "pending" and proposal.risk == "safe"


@pytest.mark.asyncio
async def test_cleanup_applies_a_safe_fix_at_once_and_records_it(env):
    await env.ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    runner = env.make(propose("clear_hold_limit_override", {"place": "gone"}), say("cleaned"))
    run = await env.run(runner, "cleanup")

    assert await env.ctx.hold_limits.overrides() == {}
    [proposal] = await env.store.list_proposals()
    assert proposal.status == "auto_applied"
    assert "cleared" in proposal.result
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert answer["status"] == "applied"
    assert "action" in kinds(await env.store.get_log(run.id))
    [event] = await env.events("agent_action_applied")
    assert event["user"] == "agent"


@pytest.mark.asyncio
async def test_cleanup_still_queues_a_risky_fix(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    runner = env.make(propose("delete_place", {"place": "old"}), say("done"))
    await env.run(runner, "cleanup")
    assert "old" in env.ctx.client.places
    assert (await env.store.list_proposals())[0].status == "pending"


@pytest.mark.asyncio
async def test_a_fix_whose_precondition_fails_is_refused_and_not_queued(env):
    env.ctx.client.places["busy"] = PlaceModel(name="busy", acquired="ci/runner", acquired_at=1.0)
    runner = env.make(propose("delete_place", {"place": "busy"}), say("done"))
    run = await env.run(runner)
    assert await env.store.list_proposals() == []
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert answer["status"] == "refused" and "acquired" in answer["reason"]
    assert run.status == "succeeded"


@pytest.mark.asyncio
async def test_an_action_of_another_task_cannot_be_proposed(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    runner = env.make(propose("delete_place", {"place": "old"}), say("done"))
    await env.run(runner, "dashboard-settings")
    assert await env.store.list_proposals() == []
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert "not available in this task" in answer["error"]


@pytest.mark.asyncio
async def test_bad_fix_arguments_are_an_error_not_a_proposal(env):
    runner = env.make(propose("delete_place", {"name": "old"}), say("done"))
    await env.run(runner)
    assert await env.store.list_proposals() == []
    assert "invalid arguments" in env.llm.calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_the_same_fix_is_queued_once_across_runs(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    for _ in range(2):
        runner = env.make(propose("delete_place", {"place": "old"}), say("done"))
        await env.run(runner)
    assert len(await env.store.list_proposals()) == 1
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert answer["status"] == "already waiting for approval"


@pytest.mark.asyncio
async def test_an_ignored_fix_is_neither_queued_again_nor_applied_by_cleanup(env):
    await env.ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    runner = env.make(propose("clear_hold_limit_override", {"place": "gone"}), say("done"))
    await env.run(runner, "dashboard-settings")
    [proposal] = await env.store.list_proposals()
    await runner.ignore(proposal.id, user="ann")

    runner = env.make(propose("clear_hold_limit_override", {"place": "gone"}), say("done"))
    await env.run(runner, "cleanup")
    assert await env.ctx.hold_limits.overrides() == {"gone": 3600}
    assert len(await env.store.list_proposals()) == 1
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert answer["status"] == "ignored by an admin"


@pytest.mark.asyncio
async def test_an_ignored_fix_stays_ignored_however_the_model_spells_it(env):
    await env.ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    runner = env.make(propose("clear_hold_limit_override", {"place": "gone"}), say("done"))
    await env.run(runner, "dashboard-settings")
    [proposal] = await env.store.list_proposals()
    await runner.ignore(proposal.id, user="ann")

    runner = env.make(propose("clear_hold_limit_override", {"place": " gone "}), say("done"))
    await env.run(runner, "cleanup")
    assert await env.ctx.hold_limits.overrides() == {"gone": 3600}
    assert len(await env.store.list_proposals()) == 1
    answer = json.loads(env.llm.calls[1]["messages"][-1]["content"])
    assert answer["status"] == "ignored by an admin"


@pytest.mark.asyncio
async def test_a_fix_is_stored_and_compared_as_validated_not_as_typed(env):
    env.ctx.client.places["p"] = PlaceModel(name="p", acquired="bob/bob", acquired_at=5000.25)
    args = {"place": "p", "holder": "bob/bob", "acquired_at": 5000.25}
    runner = env.make(
        propose("release_place", args),
        propose("release_place", {**args, "acquired_at": "5000.25", "holder": "bob/bob "}),
        propose("release_place", {**args, "acquired_at": 5000.3}),
        say("done"),
    )
    await env.run(runner)
    [proposal] = await env.store.list_proposals()
    assert proposal.args == args
    second = json.loads(env.llm.calls[2]["messages"][-1]["content"])
    assert second == {"status": "already waiting for approval", "proposal_id": proposal.id}
    # A rounded time is another hold as far as the check can tell: refused, not queued.
    third = json.loads(env.llm.calls[3]["messages"][-1]["content"])
    assert third["status"] == "refused"


@pytest.mark.asyncio
async def test_an_ignored_release_stays_ignored_when_the_model_drops_digits(env):
    env.ctx.client.places["p"] = PlaceModel(
        name="p", acquired="bob/bob", acquired_at=1767225600.123456
    )
    args = {"place": "p", "holder": "bob/bob", "acquired_at": 1767225600.123456}
    runner = env.make(propose("release_place", args), say("done"))
    await env.run(runner)
    [proposal] = await env.store.list_proposals()
    await runner.ignore(proposal.id, user="ann")

    runner = env.make(
        propose("release_place", {**args, "acquired_at": 1767225600.1234}),
        propose("release_place", {**args, "acquired_at": 1767225600.123}),
        say("done"),
    )
    await env.run(runner)
    assert len(await env.store.list_proposals()) == 1
    for i in (1, 2):
        answer = json.loads(env.llm.calls[i]["messages"][-1]["content"])
        assert answer["status"] == "ignored by an admin"


@pytest.mark.asyncio
async def test_an_ignored_tag_fix_stays_ignored_when_padded_with_no_ops(env):
    env.ctx.client.places["p"] = PlaceModel(name="p", tags={"keep": "1"})
    runner = env.make(
        propose("set_place_tags", {"place": "p", "set": {"carrier": "zcu102"}}), say("done")
    )
    await env.run(runner)
    [proposal] = await env.store.list_proposals()
    await runner.ignore(proposal.id, user="ann")

    runner = env.make(
        propose(
            "set_place_tags",
            {"place": "p", "set": {"carrier": "zcu102"}, "remove": ["not-a-tag"]},
        ),
        propose("set_place_tags", {"place": "p", "set": {"keep": "1", "carrier": "zcu102"}}),
        say("done"),
    )
    await env.run(runner)
    assert len(await env.store.list_proposals()) == 1
    assert env.ctx.client.places["p"].tags == {"keep": "1"}


@pytest.mark.asyncio
async def test_a_run_cannot_flood_the_admin_with_proposals(env):
    for i in range(30):
        env.ctx.client.places[f"p{i}"] = PlaceModel(name=f"p{i}")
    script = [propose("delete_place", {"place": f"p{i}"}) for i in range(30)]
    runner = env.make(*script, say("done"), max_steps=40)
    run = await env.run(runner)
    assert run.status == "succeeded"
    assert len(await env.store.list_proposals()) == 20
    last = json.loads(env.llm.calls[30]["messages"][-1]["content"])
    assert "no more fixes" in last["error"]


@pytest.mark.asyncio
async def test_cleanup_applying_a_fix_that_was_waiting_closes_that_proposal(env):
    await env.ctx.hold_limits.set_override("gone", 3600, updated_by="ann")
    runner = env.make(propose("clear_hold_limit_override", {"place": "gone"}), say("done"))
    await env.run(runner, "dashboard-settings")
    runner = env.make(propose("clear_hold_limit_override", {"place": "gone"}), say("done"))
    await env.run(runner, "cleanup")
    [proposal] = await env.store.list_proposals()
    assert proposal.status == "auto_applied"
    assert await env.ctx.hold_limits.overrides() == {}


# --- Housekeeping ---


@pytest.mark.asyncio
async def test_cleanup_runs_its_housekeeping_first_and_tells_the_model(env, tmp_path):
    import os
    import time

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    stale = uploads / "dead.img"
    stale.write_bytes(b"x")
    os.utime(stale, (time.time() - 3 * 86400,) * 2)

    runner = env.make(say("cleaned"))
    run = await env.run(runner, "cleanup")

    assert not stale.exists()
    log = await env.store.get_log(run.id)
    done = [e.content for e in log if e.kind == "action"]
    assert [d["action"] for d in done] == ["remove_stale_recovery_uploads"]
    first_message = env.llm.calls[0]["messages"][1]["content"]
    assert "remove_stale_recovery_uploads" in first_message
    # Event and health-run retention are off by default: said, not done.
    assert "prune_events" in first_message and "retention is off" in first_message


@pytest.mark.asyncio
async def test_other_tasks_do_no_housekeeping(env):
    runner = env.make(say("ok"))
    run = await env.run(runner)
    assert "action" not in kinds(await env.store.get_log(run.id))


# --- Approving ---


async def _pending(env, action="delete_place", args=None, task="labgrid-config"):
    runner = env.make(propose(action, args or {"place": "old"}), say("done"))
    await env.run(runner, task)
    [proposal] = await env.store.list_proposals(status="pending")
    return proposal


@pytest.mark.asyncio
async def test_approving_applies_exactly_the_stored_fix(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    env.ctx.client.places["other"] = PlaceModel(name="other")
    proposal = await _pending(env)

    runner = env.make(say("Verified: the place is gone."))
    done = await runner.approve(proposal.id, user="ann")

    assert done.status == "applied"
    assert done.decided_by == "ann"
    assert "deleted place 'old'" in done.result
    assert set(env.ctx.client.places) == {"other"}
    assert env.llm.calls == []  # the fix itself needs no model

    runs, _ = await env.store.list_runs()
    approval_run = runs[0]
    assert (approval_run.trigger, approval_run.proposal_id) == ("approval", proposal.id)
    assert approval_run.triggered_by == "ann"
    assert approval_run.status == "pending"  # waiting for its verification turn

    await runner.execute(approval_run.id)
    verified = await env.store.get_run(approval_run.id)
    assert verified.status == "succeeded"
    assert "Verified" in verified.summary
    log = await env.store.get_log(approval_run.id)
    assert kinds(log)[0] == "action"
    assert log[0].content["approved_by"] == "ann"
    # The verification turn can look but cannot propose anything.
    assert "propose_fix" not in env.llm.tool_names()
    assert "list_places" in env.llm.tool_names()
    [event] = await env.events("agent_action_applied")
    assert event["user"] == "ann"


@pytest.mark.asyncio
async def test_approving_a_fix_that_no_longer_applies_changes_nothing(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    # Someone acquired the place between the proposal and the approval.
    env.ctx.client.places["old"].acquired = "ci/runner"
    env.ctx.client.places["old"].acquired_at = 5.0

    runner = env.make()
    done = await runner.approve(proposal.id, user="ann")

    assert done.status == "stale"
    assert "acquired" in done.result
    assert "old" in env.ctx.client.places
    runs, _ = await env.store.list_runs()
    assert runs[0].status == "failed" and "not applied" in runs[0].error_message


@pytest.mark.asyncio
async def test_a_fix_is_applied_once_however_often_it_is_approved(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    runner = env.make()
    await runner.approve(proposal.id, user="ann")
    with pytest.raises(ProposalStateError):
        await runner.approve(proposal.id, user="bob")
    assert (await env.store.get_proposal(proposal.id)).decided_by == "ann"
    with pytest.raises(LookupError):
        await runner.approve(9999, user="ann")


@pytest.mark.asyncio
async def test_a_failing_fix_is_recorded_as_failed(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)

    async def broken(_name):
        raise RuntimeError("coordinator said no")

    env.ctx.client.delete_place = broken
    runner = env.make()
    done = await runner.approve(proposal.id, user="ann")
    assert done.status == "failed"
    assert "coordinator said no" in done.result


@pytest.mark.asyncio
async def test_approved_fix_stays_applied_when_the_model_cannot_verify_it(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    runner = env.make(LLMError("cannot reach the model"))
    await runner.approve(proposal.id, user="ann")
    runs, _ = await env.store.list_runs()
    await runner.execute(runs[0].id)
    run = await env.store.get_run(runs[0].id)
    assert run.status == "succeeded"
    assert "deleted place 'old'" in run.summary
    assert "could not be verified" in run.summary
    assert (await env.store.get_proposal(proposal.id)).status == "applied"


@pytest.mark.asyncio
async def test_a_fix_that_cannot_be_checked_right_now_stays_waiting(env):
    # A reconnect or a NetBox outage says nothing about the lab: approving
    # then must not close the proposal for good.
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    runner = env.make()
    env.ctx.client.connected = False
    with pytest.raises(ProposalUnavailable, match="not connected"):
        await runner.approve(proposal.id, user="ann")
    after = await env.store.get_proposal(proposal.id)
    assert after.status == "pending" and after.decided_by is None
    assert "old" in env.ctx.client.places
    assert not await env.store.has_active_run("labgrid-config")

    env.ctx.client.connected = True
    runner = env.make(say("ok"))
    assert (await runner.approve(proposal.id, user="ann")).status == "applied"


@pytest.mark.asyncio
async def test_an_interrupted_approval_is_closed_as_failed_not_left_open(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    runner = env.make()
    entered = asyncio.Event()

    async def slow_delete(name):
        entered.set()
        await asyncio.sleep(30)

    env.ctx.client.delete_place = slow_delete
    task = asyncio.create_task(runner.approve(proposal.id, user="ann"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()  # the API is shutting down, or the request was dropped
    with pytest.raises(asyncio.CancelledError):
        await task
    after = await env.store.get_proposal(proposal.id)
    assert after.status == "failed"
    assert "interrupted" in after.result
    assert not await env.store.has_active_run("labgrid-config")
    [run] = (await env.store.list_runs())[0][:1]
    assert run.trigger == "approval" and run.status == "failed"


@pytest.mark.asyncio
async def test_an_approval_the_coordinator_never_answers_is_closed_as_failed(env, monkeypatch):
    monkeypatch.setattr("app.agent.actions.APPLY_TIMEOUT", 0.05)
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    runner = env.make()

    async def hang(name):
        await asyncio.sleep(30)

    env.ctx.client.delete_place = hang
    done = await asyncio.wait_for(runner.approve(proposal.id, user="ann"), 5)
    assert done.status == "failed"
    assert "may or may not have been applied" in done.result


@pytest.mark.asyncio
async def test_ignore_and_reset(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    runner = env.make()
    ignored = await runner.ignore(proposal.id, user="ann")
    assert ignored.status == "ignored" and ignored.decided_by == "ann"
    with pytest.raises(ProposalStateError):
        await runner.approve(proposal.id, user="ann")
    assert "old" in env.ctx.client.places

    again = await runner.reset(proposal.id, user="ann")
    assert again.status == "pending"
    with pytest.raises(ProposalStateError):
        await runner.reset(proposal.id, user="ann")


# --- Queue and cancel ---


@pytest.mark.asyncio
async def test_queued_runs_are_worked_off_one_at_a_time_in_order(env):
    order = []

    def step(label):
        async def reply():
            order.append(f"{label} start")
            await asyncio.sleep(0.01)
            order.append(f"{label} end")
            return say(label)

        return reply

    runner = env.make(step("first"), step("second"))
    runner.start()
    a = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    b = await runner.enqueue("dashboard-settings", trigger="manual", triggered_by="ann")
    await runner.wait_idle()

    assert order == ["first start", "first end", "second start", "second end"]
    assert (await env.store.get_run(a.id)).summary == "first"
    assert (await env.store.get_run(b.id)).summary == "second"


@pytest.mark.asyncio
async def test_enqueue_of_an_unknown_task_is_rejected(env):
    runner = env.make()
    with pytest.raises(LookupError):
        await runner.enqueue("nope", trigger="manual", triggered_by="ann")


@pytest.mark.asyncio
async def test_a_waiting_run_can_be_cancelled_and_is_then_skipped(env):
    runner = env.make(say("never"))
    created = await env.store.create_run("cleanup", trigger="manual", triggered_by="ann")
    assert await runner.cancel(created.id) is True
    await runner.execute(created.id)
    assert (await env.store.get_run(created.id)).status == "cancelled"
    assert env.llm.calls == []
    assert await runner.cancel(created.id) is False


@pytest.mark.asyncio
async def test_a_running_run_can_be_cancelled(env):
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.sleep(30)

    runner = env.make(hang, say("after"))
    runner.start()
    first = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    second = await runner.enqueue("dashboard-settings", trigger="manual", triggered_by="ann")
    await asyncio.wait_for(started.wait(), 2)

    assert await runner.cancel(first.id) is True
    await runner.wait_idle()
    assert (await env.store.get_run(first.id)).status == "cancelled"
    # The worker carries on with the next run.
    assert (await env.store.get_run(second.id)).status == "succeeded"


@pytest.mark.asyncio
async def test_a_cancel_arriving_while_a_run_is_being_recorded_does_not_leave_it_open(env):
    runner = env.make(say("all fine"))
    runner.start()
    real_finish = env.store.finish_run
    seen = {}

    async def finish_run(run_id, **kw):
        # An admin's "Cancel run" lands just as the run completes on its own.
        if "accepted" not in seen:
            seen["accepted"] = await runner.cancel(run_id)
        return await real_finish(run_id, **kw)

    env.store.finish_run = finish_run
    run = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    await asyncio.wait_for(runner.wait_idle(), 5)
    env.store.finish_run = real_finish
    after = await env.store.get_run(run.id)
    assert seen["accepted"] is False  # too late: the run had already ended
    assert after.status == "succeeded"
    assert not await env.store.has_active_run("labgrid-config")


@pytest.mark.asyncio
async def test_a_second_cancel_while_the_first_is_recorded_does_not_leave_the_run_open(env):
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.sleep(30)

    runner = env.make(hang, say("after"))
    runner.start()
    first = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    await asyncio.wait_for(started.wait(), 2)

    real_append = env.store.append_log
    fired = []

    async def append_log(run_id, kind, content):
        if kind == "error" and not fired:
            fired.append(await runner.cancel(first.id))
        return await real_append(run_id, kind, content)

    env.store.append_log = append_log
    assert await runner.cancel(first.id) is True
    await asyncio.wait_for(runner.wait_idle(), 5)
    env.store.append_log = real_append
    assert (await env.store.get_run(first.id)).status == "cancelled"
    assert not await env.store.has_active_run("labgrid-config")


@pytest.mark.parametrize("where", ["get_run", "start_run"])
@pytest.mark.asyncio
async def test_a_cancel_at_the_very_start_of_a_run_does_not_leave_it_open(env, where):
    runner = env.make(say("fine"))
    real = getattr(env.store, where)
    inside, gate = asyncio.Event(), asyncio.Event()
    armed = {"on": True}

    async def slow(run_id, **kw):
        result = await real(run_id, **kw)
        if armed["on"] and asyncio.current_task() is runner._current_task:
            armed["on"] = False
            inside.set()
            await gate.wait()
        return result

    setattr(env.store, where, slow)
    runner.start()
    run = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    await asyncio.wait_for(inside.wait(), 5)
    assert await runner.cancel(run.id) is True
    gate.set()
    await asyncio.wait_for(runner.wait_idle(), 5)
    setattr(env.store, where, real)
    assert (await env.store.get_run(run.id)).status == "cancelled"
    assert not await env.store.has_active_run("labgrid-config")
    assert runner._cancel_requested == set()


@pytest.mark.asyncio
async def test_stopping_the_worker_as_a_run_finishes_does_not_hang(env):
    runner = env.make(say("fine"))
    runner.start()
    await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    for _ in range(200):
        await asyncio.sleep(0)
        if runner._current_task is not None:
            break
    worker = runner._worker
    # The worker's cancel arrives in the loop turn in which the run's task completes.
    runner._current_task.add_done_callback(lambda _t: worker.cancel())
    done, _pending_tasks = await asyncio.wait({worker}, timeout=2)
    assert done, "the worker swallowed its own cancellation; stop() would wait for ever"
    runner._worker = None


@pytest.mark.asyncio
async def test_a_run_left_open_without_a_worker_can_still_be_cancelled(env):
    # Belt and braces: whatever left a row 'running', an admin can close it.
    runner = env.make()
    run = await env.store.create_run("cleanup", trigger="manual", triggered_by="ann")
    await env.store.start_run(run.id, model="m")
    assert await runner.cancel(run.id) is True
    assert (await env.store.get_run(run.id)).status == "cancelled"
    assert not await env.store.has_active_run("cleanup")


@pytest.mark.asyncio
async def test_status_reports_the_running_and_waiting_runs(env):
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold():
        started.set()
        await release.wait()
        return say("done")

    runner = env.make(hold, say("two"))
    assert runner.status() == {"running_run_id": None, "queued": 0}
    runner.start()
    first = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    await runner.enqueue("cleanup", trigger="manual", triggered_by="ann")
    await asyncio.wait_for(started.wait(), 2)
    assert runner.status() == {"running_run_id": first.id, "queued": 1}
    release.set()
    await runner.wait_idle()
    assert runner.status() == {"running_run_id": None, "queued": 0}


# --- Third review round ---


async def _cancel_before_first_step(env, runner):
    runner.start()
    await asyncio.sleep(0)  # the worker now waits on the queue
    run = await env.store.create_run("labgrid-config", trigger="manual", triggered_by="ann")
    runner._queue.put_nowait(run.id)
    await asyncio.sleep(0)  # the worker created the run's task; it has not run a step yet
    assert runner._current_id == run.id
    return run, await runner.cancel(run.id)


@pytest.mark.parametrize("python_310", [False, True])
@pytest.mark.asyncio
async def test_a_cancel_before_the_runs_first_step_closes_it_and_keeps_the_worker(env, python_310):
    runner = env.make(say("fine"))
    if python_310:
        runner._worker_cancelling = lambda: None  # Task.cancelling() does not exist there
    run, accepted = await _cancel_before_first_step(env, runner)
    assert accepted is True
    await asyncio.wait_for(runner.wait_idle(), 5)
    assert (await env.store.get_run(run.id)).status == "cancelled"
    assert not runner._worker.done()
    assert runner._cancel_requested == set()
    # The worker is still there for the next run.
    after = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    await asyncio.wait_for(runner.wait_idle(), 5)
    assert (await env.store.get_run(after.id)).status == "succeeded"


@pytest.mark.parametrize("python_310", [False, True])
@pytest.mark.asyncio
async def test_two_cancels_at_the_start_of_a_run_do_not_stop_the_worker(env, python_310):
    runner = env.make(say("fine"))
    if python_310:
        runner._worker_cancelling = lambda: None
    real = env.store.finish_run
    closing, gate = asyncio.Event(), asyncio.Event()

    async def slow_finish(run_id, **kw):
        closing.set()
        await gate.wait()
        return await real(run_id, **kw)

    run, first = await _cancel_before_first_step(env, runner)
    env.store.finish_run = slow_finish
    await asyncio.wait_for(closing.wait(), 5)
    second = await runner.cancel(run.id)  # lands while the run is being closed
    gate.set()
    await asyncio.wait_for(runner.wait_idle(), 5)
    env.store.finish_run = real
    assert first is True and second is True
    assert (await env.store.get_run(run.id)).status == "cancelled"
    assert not runner._worker.done()


@pytest.mark.asyncio
async def test_stop_as_a_run_finishes_does_not_hang_where_cancelling_is_unknown(env):
    runner = env.make(say("fine"))
    runner._worker_cancelling = lambda: None  # Python 3.10
    runner.start()
    await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    for _ in range(200):
        await asyncio.sleep(0)
        if runner._current_task is not None:
            break
    worker = runner._worker

    def stop_now(_task):  # what stop() does, in the turn in which the run completes
        runner._stopping = True
        worker.cancel()

    runner._current_task.add_done_callback(stop_now)
    done, _waiting = await asyncio.wait({worker}, timeout=2)
    assert done, "the worker swallowed its own cancellation; stop() would wait for ever"
    runner._worker = None


@pytest.mark.asyncio
async def test_an_approval_cancelled_while_its_result_is_written_is_still_recorded(env):
    env.ctx.client.places["old"] = PlaceModel(name="old")
    proposal = await _pending(env)
    runner = env.make()
    real = env.store.set_proposal_status
    writing, gate = asyncio.Event(), asyncio.Event()

    async def slow(proposal_id, status, **kw):
        if status == "applied":
            writing.set()
            await gate.wait()
        return await real(proposal_id, status, **kw)

    env.store.set_proposal_status = slow
    task = asyncio.create_task(runner.approve(proposal.id, user="ann"))
    await asyncio.wait_for(writing.wait(), 5)
    assert "old" not in env.ctx.client.places  # the place is already deleted
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        await asyncio.sleep(0.01)
        if (await env.store.get_proposal(proposal.id)).status != "approved":
            break
    env.store.set_proposal_status = real
    assert (await env.store.get_proposal(proposal.id)).status == "applied"


# --- netbox-reports ---


def test_the_netbox_task_can_only_report():
    task = TASKS["netbox-reports"]
    assert task.actions == () and not task.auto_apply_safe and task.housekeeping == ()
    assert "propose_fix" not in task.tools
    assert {"netbox_boards", "netbox_proposals", "report_finding"} <= set(task.tools)
    assert task.default_cron == "30 6 * * *"


@pytest.mark.asyncio
async def test_the_netbox_task_does_not_ask_the_model_without_netbox(env):
    runner = env.make(say("should not be asked"))
    run = await env.run(runner, "netbox-reports")
    assert run.status == "succeeded"
    assert "NetBox is not configured" in run.summary
    assert env.llm.calls == [] and run.steps == 0


@pytest.mark.asyncio
async def test_the_netbox_task_reports_what_the_host_agents_posted(env):
    class NetBox:
        is_configured = True

        async def list_boards(self):
            return [{"name": "tron", "managed": True, "apply_status": "failed"}]

        async def list_proposals(self, status):
            return []

    env.ctx.netbox = NetBox()
    runner = env.make(
        call("netbox_boards", {}),
        call(
            "report_finding",
            {"severity": "error", "title": "tron: apply failing", "detail": "see NetBox"},
        ),
        propose("delete_place", {"place": "tron"}),
        say("one board is failing"),
    )
    run = await env.run(runner, "netbox-reports")
    assert run.status == "succeeded"
    assert [f["title"] for f in run.findings] == ["tron: apply failing"]
    # The task has no way to change anything, whatever the model asks for.
    assert await env.store.list_proposals() == []
    assert "not available" in env.llm.calls[3]["messages"][-1]["content"]


def test_a_report_only_task_is_not_told_to_propose_fixes():
    from app.agent.runner import system_prompt

    reporting = system_prompt(TASKS["netbox-reports"])
    assert "call propose_fix" not in reporting
    assert "cannot change anything" in reporting
    assert "call propose_fix" in system_prompt(TASKS["labgrid-config"])


def test_the_netbox_task_does_not_read_a_stopped_agent_into_the_last_good_apply():
    text = TASKS["netbox-reports"].instructions
    assert "applied_at" not in text
    assert "last_successful_apply" in text and "not when" in text


@pytest.mark.asyncio
async def test_an_error_while_closing_a_cancelled_run_does_not_stop_the_worker(env):
    runner = env.make(say("fine"))
    real = env.store.finish_run
    failed = []

    async def broken(run_id, **kw):
        if not failed:
            failed.append(run_id)
            raise RuntimeError("database is locked")
        return await real(run_id, **kw)

    run, _accepted = await _cancel_before_first_step(env, runner)
    env.store.finish_run = broken
    await asyncio.wait_for(runner.wait_idle(), 5)
    assert failed == [run.id] and not runner._worker.done()
    after = await runner.enqueue("labgrid-config", trigger="manual", triggered_by="ann")
    await asyncio.wait_for(runner.wait_idle(), 5)
    env.store.finish_run = real
    assert (await env.store.get_run(after.id)).status == "succeeded"
    # The run that could not be closed is still open, and can be cancelled again.
    assert await runner.cancel(run.id) is True
    assert (await env.store.get_run(run.id)).status == "cancelled"
