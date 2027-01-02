# Coordinator lab agent — design (2027-01-01)

## Context

The labgrid fleet drifts: places keep matches to exporters that are gone, dashboard
settings point at places that no longer exist, NetBox and labgrid disagree, exporter
YAML on a host goes stale. Today this is found by hand. The goal is an agent inside the
coordinator API, driven by a local model, that runs predefined tasks on a daily
schedule or on demand, reports what it finds, cleans up what is safe, and queues every
other fix for an admin to approve or ignore. Every run is logged.

Decided with the user:
- The model investigates with **read-only** tools. It cannot change anything directly.
- Fixes are **proposed**; an admin approves or ignores each one; an approved fix is applied.
- Cleanup: **low-risk items run automatically**, risky ones wait for approval.
- Scope: labgrid places/exporters, the dashboard's own settings, NetBox drift, exporter YAML.
- NetBox drift and exporter YAML are **not re-checked**: the `adi-lg agent` already on each
  exporter host does that and posts to NetBox. The new agent **reads those results**
  (read-only), explains and ranks them. Those fixes stay approved in NetBox. No SSH from
  the coordinator.

Further decisions (approved with the plan on 2027-01-01):
1. It lives in `coordinator/api/app/agent/` plus an admin-only dashboard page; not a
   separate service. It reuses the API's SQLite DB, coordinator client, NetBox client,
   auth and Event Log.
2. Model: the lab's local vLLM server, through its OpenAI-compatible endpoint (checked
   2027-01-01: reachable, 131k context, tool calling works). Set by env; **the whole
   feature is off when the URL or the model name is unset.**
3. No agent framework and no new dependency: a small tool-calling loop over `httpx`
   (already a dependency; `respx` is already in dev deps for tests).
4. **"Approved" runs exactly the fix that was shown.** A proposal is stored as an action
   name plus arguments. Approving executes that stored action in code, after re-checking
   that the situation it was proposed for still holds; the model then gets a short
   read-only turn to verify the result and write the outcome into the log. The model
   never gets a free-form write tool, so it cannot do something other than what was approved.
5. Every action re-checks its own precondition in code before it runs, auto or approved.
   A task aborts if the coordinator client is disconnected (`CoordinatorClient.connected`),
   because an empty cache makes everything look orphaned.
6. Tag, match and place-delete fixes are **refused on NetBox-managed boards** (the host
   agent rewrites those every cycle); the finding points to NetBox instead. If NetBox is
   configured but unreachable, those actions are refused too (managed state unknown).
7. One run at a time (single local model); further triggers queue.
8. All tasks ship **disabled**; nothing runs until an admin switches one on.
9. Two PRs: (A) core, labgrid/dashboard/cleanup tasks, page, docs; (B) the NetBox task.

## Approaches considered

- **In the coordinator API (chosen).** The data and the mutating calls are already there,
  with auth, a DB and a dashboard. Cost: this one feature depends on the model server; when it is
  down a run is logged as failed and nothing else is affected.
- **Separate service / HAL night job calling the REST API.** Keeps the API small, but
  needs a service account and a second deploy, and the approve/ignore UI would still
  have to live in the dashboard.
- **Fixed Python checks with the model only writing the summary.** Most predictable; the
  user chose an investigating agent instead. Its good part is kept: every change is a
  fixed code action with a code-checked precondition.

## Design

### Backend: `coordinator/api/app/agent/`

| File | Contents |
|---|---|
| `llm.py` | `LLMClient.chat(messages, tools)` — OpenAI-compatible `/chat/completions` over `httpx.AsyncClient`; timeout, one retry on connect error, returns message + token usage. Same shape as `app/netbox.py:NetBoxClient` (`is_configured`, lazy client, `close()`). |
| `tools.py` | Read-only tool registry (name, JSON schema, async handler). Output is compact JSON, truncated to a size cap. |
| `actions.py` | Action registry: `name`, pydantic args model, `risk` (`safe` \| `approval`), `describe(args)`, `precheck(ctx, args)`, `apply(ctx, args)`. |
| `tasks.py` | Predefined tasks: `id`, title, description, default cron, instructions (system prompt), allowed tools, allowed actions, whether safe actions auto-apply. Defined in code; the DB holds only on/off, cron and run times. |
| `store.py` | `AgentStore` (aiosqlite, same style as `board_health/store.py`, including its `croniter` next-run calculation). |
| `runner.py` | `AgentRunner`: the loop, run queue, cancel, max steps, wall-clock limit, log writing, auto-apply, approval-apply. |
| `scheduler.py` | Same loop shape as `board_health/scheduler.py` (`start/stop/_run_loop`, due tasks by `next_run_at`). |

**Tables:**
- `agent_tasks(task_id PK, enabled, cron_expression, last_run_at, next_run_at, updated_by, updated_at)` — a row per code-defined task, created at startup, disabled.
- `agent_runs(id, task_id, status[pending|running|succeeded|failed|cancelled], trigger[scheduled|manual|approval], triggered_by, started_at, finished_at, model, steps, prompt_tokens, completion_tokens, summary, findings JSON, error_message)`.
- `agent_run_log(id, run_id, ts, kind[model|tool_call|tool_result|finding|proposal|action|error], content JSON)` — one row per step, so the log viewer loads incrementally.
- `agent_proposals(id, run_id, task_id, action, args JSON, fingerprint, title, reason, risk, status[pending|approved|applied|failed|stale|ignored|auto_applied], created_at, decided_by, decided_at, result)`. `fingerprint` = hash of action + args; a pending or ignored proposal with the same fingerprint is not created again, so an ignored fix does not come back every morning (an admin can reset it).

**Read-only tools:** `list_places`, `get_place`, `list_exporters`, `list_resources`,
`list_reservations` (`CoordinatorClient.get_*`, `app/grpc_client.py`), `recent_events`
(`Recorder.get_events`), `dashboard_settings` (health schedules, hold-limit overrides,
acquisition rows), `health_summary` (latest run per place), `board_catalog` (so tag
suggestions come from `board_catalog.yaml`, not invention), `netbox_place_info`
(`NetBoxClient.get_place_info`), and in PR B `netbox_boards` / `netbox_proposals`.
Two reporting tools that write only to the agent's own tables: `report_finding(severity,
title, detail, place?)` and `propose_fix(action, args, reason)`.

**Actions:**

| Action | Risk | Precondition checked in code |
|---|---|---|
| `delete_orphan_acquisition_row` | safe | place absent from coordinator, or not held by the API |
| `clear_hold_limit_override` | safe | place absent from coordinator |
| `release_orphaned_api_hold` | safe | held by an API identity (`places/release.py:is_api_identity`) with no acquisition row, taken under `place_store.lock` — the startup reconcile rule in `main.py` |
| `prune_events` / `prune_health_runs` / `prune_agent_runs` | safe | older than the configured retention (nothing prunes these today) |
| `remove_stale_recovery_uploads` | safe | file in `recovery_upload_dir` older than 24 h (recover times out at 30 min) |
| `remove_place_from_health_schedule` | approval | place absent from coordinator |
| `delete_place_match` | approval | match currently hits no resource; board not NetBox-managed |
| `set_place_tags` | approval | place exists; board not NetBox-managed; shows the tag diff |
| `cancel_reservation` | approval | reservation still exists in the same state |
| `release_place` | approval | same holder and `acquired_at` as when proposed (`places/release.py:release_hold`) |
| `delete_place` | approval | not acquired, no matching resource, not NetBox-managed |

Safe actions auto-apply only inside the `cleanup` task; proposed by any other task they
wait for approval too. Every applied action writes an Event Log entry
(`Recorder.record_event("agent_action_applied", …)`) and a Python log line.

**Tasks (each individually on/off, own cron, "Run now"):**

| id | Default cron | What it looks for |
|---|---|---|
| `labgrid-config` | daily 06:00 | matches that hit nothing or an offline exporter, duplicate matches, places missing catalog tags, places tagged `disabled` for a long time (finding only), stale reservations |
| `dashboard-settings` | daily 06:10 | schedules, hold limits and acquisition rows naming places that no longer exist; schedules failing every run |
| `cleanup` | daily 06:20 | the safe actions above (auto) plus anything risky it finds (proposed) |
| `netbox-reports` (PR B) | daily 06:30 | what the host agents posted to NetBox: open proposals and failed applies per board, boards with no NetBox record, managed boards whose apply is failing. Findings only, each linking to NetBox. Skipped when NetBox is not configured. |

**NetBox reads (PR B).** Extend `app/netbox.py:NetBoxClient` with two cached read
methods on the DUT plugin API: `GET /api/plugins/dut/boards/` (fields include `managed`,
`state`, `exporter_host`, `apply_status`, `apply_message`, `applied_at`) and
`GET /api/plugins/dut/proposals/` (read-only viewset: `board_name`, `host`, `kind`,
`summary`, `found`, `netbox`, `applicable`, `status`). Known limit: the plugin's REST API
does not expose per-check results or a last-report time, so "host agent has gone quiet"
cannot be detected in v1; that needs a small endpoint in `netbox-dut` and is out of scope here.
The managed-board guard in call 6 uses the same boards read and lands in PR A.

**Settings** (`app/config.py`, `LG_` prefix; also `coordinator/docker-compose.yml`
passthrough and `coordinator/.env.example`): `AGENT_LLM_URL`, `AGENT_LLM_MODEL`,
`AGENT_LLM_API_KEY` (SecretStr, optional), `AGENT_LLM_TIMEOUT_SECONDS` (120),
`AGENT_MAX_STEPS` (30), `AGENT_RUN_TIMEOUT_SECONDS` (900), `AGENT_RUN_RETENTION_DAYS` (30),
`EVENT_RETENTION_DAYS` (0 = keep), `HEALTH_RUN_RETENTION_DAYS` (0 = keep).

**Router** `app/routers/agent.py`, prefix `/agent`, all `Depends(require_admin)`
(`app/auth/dependencies.py`):
`GET /status` · `GET /tasks` · `PUT /tasks/{id}` (enabled, cron) · `POST /tasks/{id}/run` (202) ·
`GET /runs` · `GET /runs/{id}` (with log; `?after=` for incremental) · `POST /runs/{id}/cancel` ·
`GET /proposals?status=` · `POST /proposals/{id}/approve` · `POST /proposals/{id}/ignore` ·
`POST /proposals/{id}/reset`. With the feature off, `/status` returns `{"enabled": false}`
and the rest return 404.

**Wiring** in `app/main.py` lifespan: create `AgentStore`, `LLMClient`, `AgentRunner`,
`AgentScheduler` after `place_hold_enforcer`; mark runs left `running` by a restart as
failed; stop in reverse order on shutdown.

**Logging:** (1) the per-run step log in the DB, shown in the dashboard; (2) standard
`logging` under `app.agent.*` in the container log; (3) Event Log entries for a run
finishing or failing and for every applied action.

### Web: `coordinator/web/src`

- `api/agent.ts`, `hooks/useAgent.ts` (react-query, polling like `hooks/useBoardHealth.ts`: runs 5 s, an active run 1.5 s), `pages/Agent.tsx`.
- Page follows `pages/BoardHealth.tsx`: `Tabs` — **Tasks** (switch, cron preset/custom editor, last/next run, Run now), **Proposed fixes** (pending list: what will change, why, Approve / Ignore; filter for past decisions), **Runs** (history table; step log in a `Modal`).
- Route `/agent` under `RequireAdmin` in `App.tsx`; link from `components/AccountMenu.tsx` beside the existing admin-only Users link (the sidebar has no admin filtering).
- Tests in the existing style: `vi.mock` the API module for the page, `vi.spyOn(fetch)` for the API file.

## Changes made while building

- **Housekeeping runs in code.** The four prune actions (`prune_events`,
  `prune_health_runs`, `prune_agent_runs`, `remove_stale_recovery_uploads`) take no
  arguments, so the cleanup task runs them itself before the model starts and tells the
  model what they did. The model cannot request them. One with nothing to do changes and
  logs nothing.
- **Approval is synchronous.** `POST /proposals/{id}/approve` applies the stored action
  before it answers, so the admin sees `applied`, `stale` or `failed` at once; the model's
  read-only verification is queued as a separate run with trigger `approval`.
- **Offline exporters.** A new `Recorder.get_exporter_last_seen()` lets `list_exporters`
  name the exporters that were seen before and are not connected now. The first run
  against a real model proposed deleting a match whose exporter was only offline; with
  this the task instructions tell it to report the exporter as down instead.
- **Plain-text summaries.** The model adds Markdown despite the prompt; the runner strips
  the markers before storing a summary.
- **Startup wiring** lives in `app/agent/setup.py` (`start_agent` / `stop_agent`), called
  from the `main.py` lifespan, so it can be tested without the whole app.
- **Retention settings** `LG_EVENT_RETENTION_DAYS` and `LG_HEALTH_RUN_RETENTION_DAYS`
  default to 0 (keep everything): enabling cleanup never deletes history by surprise.

## Changes after the independent review of PR #253

- **Last look, then the request.** `delete_place`, `delete_place_match` and
  `set_place_tags` ask NetBox first and read the place last, with nothing awaited between
  that read and the coordinator request. labgrid deletes an acquired place without
  complaint, so a place acquired during the NetBox lookup must be seen.
- **Every read checks the connection** (`_live_place`), not only the entry to an action.
- **`ActionUnavailable`** (a kind of refusal): the precondition could not be checked
  (coordinator disconnected, NetBox not answering). An approval then leaves the proposal
  pending and answers 503; only a changed situation makes a proposal stale.
- **Proposals are stored and compared in validated form**, so a fix the admin ignored
  stays ignored however the model spells its arguments. `release_place` matches the
  acquire time to the millisecond, like the dashboard's own release.
- **Interrupted approvals** are closed as failed ("check the lab"), in the request and
  again at startup. A cancel that arrives while a run's outcome is being written no longer
  leaves the run open, and a run left `running` without a worker can be cancelled.
- `delete_place_match` refuses an acquired place; `remove_place_from_health_schedule`
  refuses `*`; `delete_orphan_acquisition_row` leaves records younger than 15 minutes
  (an acquire labgrid has not answered keeps its record).
- A run may propose at most 20 fixes. The `agent_run_finished` event no longer repeats
  the error text (the Event Log is readable without signing in). Redaction covers nested
  parameters and credentials inside URLs.

## Changes after the second review (head 08450f0)

- **Proposals are stored as the change they make** (`prepare_action`, per-action
  `canonical`): `release_place` keeps the hold's own `acquired_at`, not the model's copy;
  `set_place_tags` keeps only the tags that would change, sorted. Padding a fix with
  no-ops or dropping digits no longer gets past an ignored fix.
- `release_place` takes the place lock itself and reads the hold, connection included,
  after the wait.
- **Time bound.** A check or apply may take `APPLY_TIMEOUT` (60 s). A check that does not
  finish, or fails with a coordinator error, is "cannot be checked" (the proposal stays
  pending). An apply that does not finish closes the proposal as failed, "may or may not
  have been applied".
- `delete_place` and `delete_place_match` leave a place allocated to a reservation alone,
  and refuse as "cannot be checked" while the coordinator reports no resources at all.
- A cancel during the first database calls of a run closes the run; stopping the worker in
  the loop turn in which a run finishes no longer hangs.
- A task's `last_run` is its newest run of its own and `active` says whether one is
  waiting or running; the page uses `active` for "Run now".

Not changed, on purpose:
- Approve stays one click: the card shows the exact change and the reason, and the fix is
  re-checked in code at that moment.
- `release_orphaned_api_hold` treats any `*/web-dashboard` holder as this API, like the
  existing startup reconcile. Two API instances on one coordinator are not supported by
  the dashboard in general.
- The proposals list shows the newest 200 per filter; the tab count is exact.

## PR B as built: the `netbox-reports` task

- `NetBoxClient.list_boards()` / `list_proposals(status)`: read-only, every page, reduced to
  the fields the model needs plus a link to the NetBox page (`public_url`). `None` when the
  DUT plugin is not installed (404); any other failure raises, so the tool answers with an
  error instead of "nothing found". Answers are cached for the client's TTL.
- Tools `netbox_boards` (adds `has_place` per board and `places_without_a_board`) and
  `netbox_proposals` (default status `open`).
- Task `netbox-reports`, 06:30 UTC, `requires_netbox`: without NetBox the run succeeds at
  once with a summary saying so and the model is not called. It has no actions and no
  `propose_fix` tool.
- Also in this PR, from the third review of PR A (approved with nits): a cancel before a
  run's first step closes the run and keeps the worker (also on Python 3.10, where the
  worker could die); the records written after an approved change are protected from a
  cancelled request; a release labgrid does not answer is reported as "may or may not
  still go through".

### After the review of PR B (head 0f25f8c, approved with nits)

- `applied_at` in the plugin is the last apply that **succeeded**; `pending` and `failed`
  leave it alone. The "pending for more than a day means the host agent stopped" rule was
  wrong in both directions and is gone. The field is passed on as
  `last_successful_apply` and the task is told what it is.
- The NetBox tools answer in pages of 25 with `total` / `next_offset`; `counts` and
  `places_without_a_board` come before the rows and cover every board; boards whose apply
  failed or is pending are sorted first. Long `found` / `netbox` values are shortened.
- NetBox failures reach the model as the client's short description, without the request
  URL. A 404 after the first page and a list longer than `MAX_ROWS` are errors, not a
  missing plugin or a short list.
- `netbox_boards` refuses to compare while the coordinator is disconnected.
- A task without `propose_fix` gets a prompt that says it can only report.
- A database error while closing a cancelled run no longer stops the worker.

### After the re-review of PR B (head 7f7389c, request changes)

A page of 25 rows could still exceed the 12,000-character cap with ordinary proposal rows,
and the model would then skip the cut rows by following `next_offset`. Pages are now
filled by size (`_paged`): as many whole rows as fit, at least one, with `next_offset`
counting the rows really returned. Each text field of a row is limited to 240 characters,
`found` / `netbox` are shortened structurally (no JSON inside a JSON string), and the list
of places without a board is limited to about 2,500 characters with its total alongside.
An offset sent as text or as a whole float is accepted.
