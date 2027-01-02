Lab Agent
=========

The lab agent is an optional part of the coordinator dashboard. A model behind an
OpenAI-compatible endpoint (for example a local vLLM server) runs a fixed set of tasks that
look for configuration problems and clean up leftovers, on a daily schedule or when an admin
starts one by hand.

The model only reads. Every change to the lab is one of a fixed list of actions that the
dashboard carries out itself, after checking in code that the action still applies. Low-risk
cleanup is applied at once; everything else waits on the **Lab agent** page until an admin
approves or ignores it. Every run keeps a step-by-step log.

The page is at ``/agent`` (account menu → **Lab agent**) and is for admins only.

.. image:: /_static/screenshots/agent-fixes.png
   :alt: The Proposed fixes tab of the Lab agent page

On this page:

- `Enable it`_
- `Tasks`_
- `Proposed fixes`_
- `What the agent may change`_
- `Runs and logs`_
- `Boards managed from NetBox`_
- `NetBox reports`_
- `Settings`_
- `REST API`_

Enable it
---------

Set the model endpoint in ``coordinator/.env`` and restart the API container:

.. code-block:: bash

   # coordinator/.env
   LG_AGENT_LLM_URL=http://llm.example.lan:8000/v1
   LG_AGENT_LLM_MODEL=<a model the endpoint lists under /v1/models>

The endpoint must serve ``/chat/completions`` with tool calling. The agent is off, and the
page says so, unless both values are set. Nothing runs after enabling it: every task starts
switched off, and the model is first called when an admin switches a task on or presses
**Run now**.

Lab data (place names, matches, tags, resource parameters, Event Log entries) is sent to the
model endpoint, so point it at a model you run yourself. Resource parameters whose name looks
like a secret (password, token, key) and credentials inside URLs are left out.

Tasks
-----

.. list-table::
   :header-rows: 1
   :widths: 22 14 64

   * - Task
     - Default time
     - What it looks for
   * - Labgrid configuration check
     - 06:00 UTC
     - Place matches that select no resource, duplicate matches, places without the tags CI
       needs (values are taken from the board catalog), places left ``disabled``, stale
       reservations.
   * - Dashboard settings check
     - 06:10 UTC
     - Board health schedules, per-place hold limits and acquisition records that name a
       place which no longer exists; schedules that fail every run.
   * - Cleanup
     - 06:20 UTC
     - Leftovers: expired log data, recovery uploads left on disk, records and holds that
       belong to nothing. The only task that applies low-risk fixes by itself.
   * - NetBox reports
     - 06:30 UTC
     - What the :doc:`netbox-agent` on each exporter host reported to NetBox: boards whose
       last apply failed or is still pending, changes waiting for a decision in NetBox,
       boards and places that exist on one side only. It reports only; see
       `NetBox reports`_.

Each task has its own switch, its own schedule (a preset or a five-field cron expression, in
UTC) and a **Run now** button. Runs are queued and executed one at a time. A task that is
still running when its next scheduled time comes skips that time.

An exporter that is offline is not treated as a configuration error. The agent can see which
exporters the dashboard has seen before, reports such an exporter as down, and proposes to
delete a match or a place only when its exporter has never been seen.

Proposed fixes
--------------

A fix is stored as an action and its arguments, and shown with the model's reason.

- **Approve** applies exactly the stored action. The dashboard first checks that the
  situation the fix was proposed for still holds. If it does not (the match selects a resource
  again, the place has a new holder), nothing is changed and the fix is marked *No longer
  applicable* with the reason. After a fix is applied, the model gets one read-only run to
  check the result; its verdict is in the run list as an *After approval* run.
- **Ignore** keeps the fix from being proposed again on later runs. **Bring back** under the
  *Ignored* filter undoes that.

If the lab cannot be checked at that moment (the API is reconnecting to the coordinator, or
NetBox does not answer), Approve changes nothing and the fix stays waiting. An approval that
is cut off by an API restart, or that the coordinator does not answer within a minute, is
marked *Failed* with a note to check the lab, because the dashboard cannot know whether the
change went through.

The same fix is never listed twice: while one is waiting or ignored, a later run that finds
the same problem is told so and moves on. A fix is recognised by the change it would make,
not by how the model words it: a tag fix by the tags that would actually change, a release
by the hold itself. One run can propose at most 20 fixes.

Two consequences of that rule:

- A tag fix that sets two tags and a fix that sets one of them are different fixes. Ignoring
  the first does not ignore the second.
- The API re-reads when a place was acquired after it restarts or reconnects to the
  coordinator. An ignored release of a hold that is still there can then be proposed once
  more.

What the agent may change
-------------------------

Applied automatically, by the Cleanup task only:

- Remove the dashboard's acquisition record of a place that no longer exists or that the
  dashboard no longer holds. A record younger than 15 minutes is left alone.
- Clear a per-place hold limit whose place no longer exists.
- Release a place the dashboard holds although no dashboard user owns the hold.
- Delete Event Log entries, board health runs (the latest run of each place is kept) and the
  agent's own runs that are older than their retention. Retention ``0`` keeps everything, and
  that is the default for the Event Log and board health runs.
- Delete recovery image uploads older than a day that an interrupted recovery left on disk.

Only after approval, in every task:

- Take a place that no longer exists out of a board health schedule.
- Delete a match that selects no resource, from a place that is neither acquired nor
  allocated to a reservation.
- Set or remove tags on a place.
- Cancel a reservation.
- Release a place from its holder (only the hold that was seen when the fix was proposed).
- Delete a place that is not acquired, not allocated to a reservation, and whose matches
  select no resource.

Nothing is deleted as "matching no resource" while the coordinator reports no resources at
all. That is the state just after a coordinator restart, before the exporters are back.

The first three automatic items also wait for approval when a task other than Cleanup
proposes them. The model cannot do anything that is not on this list: power, consoles, boot,
recovery and exporter hosts are out of its reach.

A task stops without changing anything while the API is not connected to the coordinator,
because an empty view of the lab would make everything look like a leftover.

Runs and logs
-------------

The **Runs** tab lists every run with who or what started it, its status, duration, number
of findings and the model's summary. **View** opens the run: summary, findings, and the step
log with each tool the model called, the answer it got, each proposal, each applied action
and each error.

Two more places record what the agent did:

- The :ref:`Event Log <dashboard-event-log>` gets an ``agent_run_finished`` entry per run
  (run number, status and counts; the error of a failed run is only in the run's own log)
  and an ``agent_action_applied`` entry, with the place and the approving admin, for every
  change.
- The API container log carries the same under the ``app.agent`` loggers.

A run fails, and says why, when the model cannot be reached, does not answer within
``LG_AGENT_LLM_TIMEOUT_SECONDS``, or the run exceeds ``LG_AGENT_MAX_STEPS`` or
``LG_AGENT_RUN_TIMEOUT_SECONDS``. Findings recorded before the failure are kept. The rest of
the dashboard does not depend on the model.

Boards managed from NetBox
--------------------------

For a board that is **managed** in NetBox, the :doc:`netbox-agent` on its exporter host
rewrites the place's matches and tags from NetBox on every cycle. The lab agent therefore
refuses to change tags or matches of such a place, or to delete it, and the finding says to
make the change in NetBox. With NetBox configured (see :ref:`coordinator-netbox`) but not
answering, these three actions are refused for every place, because the agent cannot tell
whether a board is managed.

NetBox reports
--------------

The agents on the exporter hosts compare each host with NetBox on their own schedule and post
the result to NetBox. The **NetBox reports** task does not repeat those checks and does not
log in to any host. It reads two lists from NetBox's DUT plugin, read-only:

- the boards, with their state, whether they are managed, and the status and message of the
  last apply on the exporter host;
- the changes the host agents proposed and that nobody has decided yet.

From those it reports, most urgent first: boards whose apply failed (with the host agent's
own message), boards whose apply is pending and what it is waiting for, open proposals per
board (marked when NetBox cannot apply one by itself), active boards without a labgrid place,
and places NetBox has no board for. Every finding links to the board or proposal in NetBox,
because that is where these are approved, dismissed or retried. This task can propose nothing
on the Lab agent page.

The task needs ``LG_NETBOX_URL`` and ``LG_NETBOX_TOKEN`` (see :ref:`coordinator-netbox`); the
token needs view permission on the DUT plugin's boards and proposals. Without NetBox the run
ends at once, saying so, and the model is not asked. NetBox answers are reused for a minute.

The plugin's REST API does not say when a host agent last reported, so a host agent that has
stopped altogether is not detected by this task. The time NetBox keeps per board is that of
the last apply that succeeded; the task is told not to read more into it.

The model reads both lists a page at a time, and a page never holds a cut-off row: long
texts are shortened within the row instead. A run is limited to ``LG_AGENT_MAX_STEPS`` steps,
so a fleet of several hundred boards needs a higher limit for this task to read all of them.
With more than 2000 boards, or 2000 proposals in one status, the list is not read and the
task reports that instead of a partial picture.

Settings
--------

.. list-table::
   :header-rows: 1
   :widths: 38 12 50

   * - Variable
     - Default
     - Meaning
   * - ``LG_AGENT_LLM_URL``
     - unset
     - Base URL of the OpenAI-compatible endpoint, ending in ``/v1``.
   * - ``LG_AGENT_LLM_MODEL``
     - unset
     - Model name to request.
   * - ``LG_AGENT_LLM_API_KEY``
     - unset
     - Bearer token, if the endpoint needs one.
   * - ``LG_AGENT_LLM_TIMEOUT_SECONDS``
     - ``120``
     - Limit for one model call.
   * - ``LG_AGENT_MAX_STEPS``
     - ``30``
     - Model turns in one run (1 to 200).
   * - ``LG_AGENT_RUN_TIMEOUT_SECONDS``
     - ``900``
     - Limit for a whole run.
   * - ``LG_AGENT_RUN_RETENTION_DAYS``
     - ``30``
     - Agent runs and logs older than this are deleted by Cleanup. ``0`` keeps them.
   * - ``LG_EVENT_RETENTION_DAYS``
     - ``0``
     - Event Log entries older than this are deleted by Cleanup. ``0`` keeps them.
   * - ``LG_HEALTH_RUN_RETENTION_DAYS``
     - ``0``
     - Board health runs older than this are deleted by Cleanup. ``0`` keeps them.

REST API
--------

All routes are under ``/api/agent`` and need an admin session. While the agent is not
enabled, ``/status`` answers ``{"enabled": false}`` and the others answer ``404``.

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Route
     - Purpose
   * - ``GET /status``
     - Model name, the running run, queue length, number of fixes waiting.
   * - ``GET /tasks``
     - Tasks with switch, schedule, last run and the actions each may use.
   * - ``PUT /tasks/{id}``
     - Set ``enabled`` and/or ``cron_expression``.
   * - ``POST /tasks/{id}/run``
     - Queue a run now (``409`` while the task is queued or running).
   * - ``GET /runs``, ``GET /runs/{id}``
     - Run history; one run with its log (``?after=<log id>`` for new entries only).
   * - ``POST /runs/{id}/cancel``
     - Cancel a queued or running run.
   * - ``GET /proposals?status=``
     - Proposed fixes, optionally by status.
   * - ``POST /proposals/{id}/approve``, ``/ignore``, ``/reset``
     - Apply, ignore, or bring back a fix. Approve answers ``503`` and leaves the fix
       waiting when the lab cannot be checked.
