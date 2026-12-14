NetBox Agent
============

``adi-lg agent once`` is the agent that runs on each exporter host. It compares what NetBox says
each board should be with what the host actually runs, and posts the result to NetBox, where it
shows as check results and proposed changes. It never changes NetBox intent by itself: a person
applies a proposal in the NetBox UI.

For boards a person has switched to **managed** in NetBox, it also deploys the board's exporter
config from NetBox and keeps the board's coordinator place in step (see
`Apply (managed boards)`_). For every other board it only reports: it changes nothing on the
host or the coordinator.

What it reads
-------------

- **This host** (read-only): serial adapters, JTAG cables, SD muxes and Vivado installs, found
  with the same probe ``adi-lg netbox add-hardware`` uses. It does not open any serial device.
  The exporter configs from ``/etc/labgrid`` and the ``labgrid-exporter`` systemd units are
  rendered with ``{{ env[...] }}`` left as text.
- **The exporter units**: system units in ``/etc/systemd/system`` and user units in
  ``~/.config/systemd/user``. ``$VAR`` and ``${VAR}`` in a unit are expanded from its
  ``Environment=`` and ``EnvironmentFile=`` lines (for example ``-n ${LG_EXPORTER_NAME}`` with
  ``/etc/default/labgrid-exporter``); those files are read only for that, and their values are
  never sent, only the resulting config path and exporter name. A unit without ``-n`` is named
  after the full hostname, as labgrid does. When two configs claim the same exporter name, the
  one whose unit ``systemctl is-active`` reports running is used (a user unit is asked about
  only for the agent's own user); the other is still listed in the report.
- **NetBox**: the board spec (``/api/plugins/dut/specs/<name>/``), the setups, and the boards
  whose exporter host is this host's device.
- **The coordinator** (open ``GET /api/places``, ``/api/resources``, ``/api/catalog``; no login
  for the checks; the apply step logs in, see below).
  ``LG_COORDINATOR`` is the coordinator's gRPC address, the same one the exporter uses (for
  example ``coordinator.example.com:20408``); the agent reads the REST API on that host's port
  8000, or at ``ADI_LG_API`` / ``LG_API`` when set.

A board is a coordinator place whose matches point at an exporter this host runs, plus any
board NetBox lists for this host. The board name is the place name, which must equal the
NetBox device name.

What it posts
-------------

One report per run to ``/api/plugins/dut/agent/report/`` (``report_version`` 2): the host
name (``host``, ``AGENT_HOST``) and its NetBox device (``host_device``, ``AGENT_HOST_DEVICE``:
NetBox ties the scan and the apply results to that device), the host hardware, the exporter configs (path, exporter name, groups), two check levels per board (the
records agree; the hardware is present), proposed fixes, and an ``applies`` list with one apply
result per managed board (see `Apply (managed boards)`_). Any value whose key looks like a password, token,
secret, credential or API key is replaced with ``<redacted>`` before it leaves the host, and
NetBox redacts again. Redaction is by key only: a secret embedded in a URL or a command string
under a key that does not look secret is not caught, so keep secrets in ``{{ env[...] }}``
placeholders or under secret-named keys. If one board fails (including a 5xx from NetBox for
its spec), only that board is reported ``unknown``.

``adi-lg agent once --dry-run`` prints the report as JSON instead of posting it, and changes
nothing on the host or the coordinator: each managed board's apply result says what a real run
would do. After posting it prints one summary line, including how many checks NetBox stored or
skipped, how many entries it rejected (each rejection is also logged as a warning) and the
apply results by status.

Exit status
-----------

- **0**: the report was posted.
- **1**: nothing was posted. NetBox is down (it could not be reached, answered 5xx for the
  setups, the board list or the report, or for every board's spec) or refused the request
  (for example a bad token). One line says why.
- **2**: the report was posted, but something needs a person; one ``ERROR`` line says what:

  - The coordinator could not be reached. No records are compared: every board's two checks
    are ``unknown`` with the item "coordinator unreachable; records not compared", and no
    proposals are sent, so NetBox keeps the open ones. The hardware scan and the configs are
    still reported.
  - The host runs exporter configs but no coordinator place matches them (and NetBox lists no
    board for the host), so no board was checked.
  - An exporter unit's name or config path could not be worked out, for example because its
    ``EnvironmentFile=`` is not readable by the agent's user, or it uses ``%i`` (other than the
    per-board template unit ``labgrid-exporter@.service``, which is known). The line names the
    unit and the file, never their contents; that unit's boards are not matched.
  - Managed boards need applying but the coordinator login failed (or no login is set), the
    agent's state file is unreadable, or the apply directory ``/var/lib/labgrid`` is missing or
    not writable. Those boards are reported ``pending`` and nothing was changed.

Apply (managed boards)
----------------------

A **managed** board has its exporter config deployed by the agent on the board's exporter host,
straight from NetBox. The Add board wizard creates boards managed; an existing board is
switched with **Manage** in the Apply panel of its Board page in NetBox, which is refused until
the board's check 1 passes and its exporter is running. **Stop managing** switches it back.
NetBox's operations guide ("Managed boards") describes the buttons and the apply statuses; this
section describes what the agent does on the host.

Only boards whose NetBox exporter host is this host are touched, and only boards NetBox marks
``managed`` (plus boards the agent applied before whose spec now says ``managed: false``: that
is Stop managing). A board whose name is not a plain NetBox board name (letters, digits,
``_``, ``.``, ``-``) is reported ``failed`` and left alone.

**Each run**, after the checks, for every managed board:

1. Render the board's config from the spec, with credentials as real values (the file is
   written mode 0600; logs and the report never contain values, only resource class and key
   names).
2. If the result is what the agent last applied, the file on disk matches and the unit is
   running, the board is ``in_sync`` and nothing happens.
3. Otherwise, if the board's coordinator place is acquired (for example by a CI job), the board
   is ``pending`` ("waiting for <place> to be released") and the agent retries next run.
4. Otherwise it **holds the place** (acquires it as the agent's coordinator user), keeps the
   current file as ``<board>.yaml.prev``, writes the new file atomically, restarts
   ``labgrid-exporter@<board>.service`` (enables and starts it if new), waits up to 60 seconds
   for the coordinator to list all of the board's resources as available from the restarted
   exporter, sets the place's only match to ``dut-<board>/<GROUP>/*`` and its tags to the
   spec's (creating the place if missing), and releases it: ``in_sync``.
5. If the restart, the resource wait or any other step fails, it puts the previous file back,
   restarts (or, for a board that never ran, stops and disables the unit), puts the place's
   match and tags back if it had changed them, and releases the place: ``failed`` with the
   reason. When nothing is recorded as applied but a generated file runs (after Stop managing
   and Manage), that file is what is put back, so the board stays up. A failed config is not
   retried every run; only when the rendered file changes (a NetBox edit, a template change, a
   new scan value) or after Stop managing and Manage. A failure before anything was changed
   (a read of the host fails) is ``pending`` and retried next run.

A board is only applied this way when its place does not exist yet, has no match, already
points at ``dut-<board>``, or the agent applied it before. A place that matches an exporter this
host does not run (or the agent cannot tie to one of its configs) is ``failed`` ("place points
at an exporter this host does not run"): applying would start a second exporter for the board
with nothing saved to undo it.

**Every difference is applied**, whatever caused it, so an agent upgrade with changed templates
can change every managed board on a host within one run. Upgrade one host first and wait until
its boards are ``in_sync`` and its next hardware tests are green.

**The switch.** The first apply of an existing board moves it off the host's hand-written
exporter file, only when this run's check 1 for the board passes (otherwise ``pending``, "check
1 does not pass yet") and every place that hand exporter serves is free (all are held while it
runs). The agent saves the board's group to ``<board>.handmade.yaml`` (with the place's old
match), writes and starts the board's own exporter and waits for its resources, and only then
removes the group from the hand file (through the hand-file helper; when the file is then empty
the host exporter is stopped and disabled, otherwise restarted, and its other groups' resources
are waited for), and points the place at ``dut-<board>``. Any failure puts the hand file, its
exporter and the match back; a new exporter that never comes up costs the hand exporter no
restart. After a cleanly undone switch the saved group is moved to
``<board>.handmade.yaml.failed``. A host exporter a person stopped is
never started: its boards wait (``pending``). A hand exporter that runs as a systemd *user* unit
is not switched (``failed``, "hand exporter runs as a user unit").

**Stop managing.** On a switched board the agent puts the saved group back in the hand file,
restarts the host exporter, stops and disables ``labgrid-exporter@<board>``, waits for every
group of the host exporter to be back on the coordinator, restores the old match, moves the
saved group to ``<board>.handmade.yaml.reverted`` and keeps the generated file as
``<board>.yaml.stopped``; again only when every place of that hand exporter is free. On a board
the wizard created (no saved hand config) it only stops updating: the last generated file and
its unit keep running, so the board never goes offline. Either way it reports ``not_managed``
and forgets the board, so a later Manage starts clean; this is also how a ``failed`` board is
retried at once. Until then the board is reported ``pending`` (for example while a place is in
use). If Stop managing fails, the switch is put back (the board keeps running on
``dut-<board>``), the board is reported ``failed`` and is **not** retried every run: press
Manage, then Stop managing again to retry.

**Moving or deleting a board.** Press Stop managing and wait until the board's Apply status is
*Not managed* before you change its exporter host or delete it in NetBox. The agent only acts on
boards whose exporter host is its own host, so a board moved or deleted while managed is never
reverted: its ``labgrid-exporter@<board>`` unit keeps running and its saved hand config stays in
``/var/lib/labgrid``.

**Nothing is applied** in a run where NetBox or the coordinator can't be reached, the
coordinator login is missing or fails, or the agent's state file can't be read: every managed
board is ``pending`` with the reason, and no file, unit or place is touched. Only one apply runs
at a time per host: a second ``adi-lg agent once`` while the timer's run is applying reports
"another agent run is applying". A place the agent's own user still holds from a run that
crashed is released at the start of the next one.

Files and units
~~~~~~~~~~~~~~~

All in ``/var/lib/labgrid``, owned by the agent's user:

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - File
     - What
   * - ``<board>.yaml``
     - The generated config. It starts with three ``##`` lines (generated by ``adi-lg agent``
       from NetBox device ``<board>``, do not edit; the spec hash; the applied hash and UTC
       time), then the YAML. ``##`` because labgrid reads a single ``#`` line in an exporter
       file as a template statement. The applied hash is ``sha256:`` plus the SHA-256 of the
       YAML after the header.
   * - ``<board>.yaml.prev``
     - The config before the last change.
   * - ``<board>.handmade.yaml``
     - The board's group as it was in the host's hand-written exporter file, saved by the switch.
   * - ``<board>.handmade.yaml.failed``
     - The saved group after a switch failed and was undone cleanly (the hand file has it
       again). For reference only: Stop managing never puts it back.
   * - ``<board>.handmade.yaml.reverted``
     - The saved group after Stop managing put it back in the hand file. For reference only.
   * - ``<board>.yaml.stopped``
     - The last generated config, kept after Stop managing.
   * - ``agent-state.json``
     - What the agent last applied per board (applied hash, failed hash, whether it was
       switched, and a failed Stop managing with its reason).
   * - ``agent.lock``
     - Held while a run applies.

Each managed board runs its own exporter: the systemd unit ``labgrid-exporter@<board>.service``
(an instance of the template unit ``labgrid-exporter@.service``), which runs
``labgrid-exporter -n dut-<board> /var/lib/labgrid/<board>.yaml`` against the coordinator. On
the coordinator the exporter is named ``dut-<board>``; the place keeps its name, so CI and
anything else that uses the place is unaffected.

What NetBox gets
~~~~~~~~~~~~~~~~

The report's ``applies`` list has one entry per managed board on this host, and per board
being stopped (Stop managing pressed, not yet reverted):
``{"board", "status", "message", "applied_hash", "at"}``. ``status`` is ``in_sync``,
``pending``, ``failed`` or ``not_managed``; ``message`` is one line (at most 200 characters)
saying why a board waits or what failed; ``applied_hash`` is the hash of the file now running;
``at`` is the UTC time of the run. NetBox shows them in the board's Apply panel.

Install
-------

On the exporter host, with labgrid-plugins installed in a virtualenv:

1. Copy ``exporter_configs/agent/agent.env.example`` to ``/etc/labgrid/agent.env`` (mode 0600)
   and fill in ``NETBOX_URL``, ``NETBOX_TOKEN``, ``LG_COORDINATOR`` (the gRPC address) and
   ``LG_EXPORTER_CONFIGS``. ``LG_EXPORTER_CONFIGS`` is required under systemd: it is the
   ``exporter_configs`` directory of a labgrid-plugins checkout (for example
   ``/home/<user>/labgrid/agent-src/exporter_configs``), and the service runs in ``/``, where
   the default search finds nothing. Set ``AGENT_HOST_DEVICE`` (default ``AGENT_HOST``, which
   defaults to the short hostname) to the host's NetBox device name: the agent picks its boards
   by it, and the report names it so NetBox links the host and accepts its apply results. To
   apply managed boards, also set ``LG_COORDINATOR_USER`` and ``LG_COORDINATOR_PASSWORD``: the
   coordinator user the agents acquire places and write matches and tags as. It must be an
   account used only by the agents: at the start of each apply the agent releases every place of
   this host held by that user (a hold left by a run that crashed). Without them the agent only
   reports, and managed boards stay ``pending`` ("coordinator login failed"). The password is
   never logged or reported.
2. Copy ``adi-lg-agent.service`` and ``adi-lg-agent.timer`` to ``/etc/systemd/system``. In the
   service, replace ``<user>`` in ``User=`` with the account that owns the exporter configs
   (and runs any user-level exporter unit), and point ``ExecStart=`` at that venv's
   ``bin/adi-lg agent once`` (default ``/home/<user>/labgrid/agent-venv``). The unit is not
   sandboxed (no ``NoNewPrivileges=``, ``ProtectSystem=`` or ``ProtectHome=``): to apply managed
   boards the agent runs ``sudo -n systemctl`` on ``labgrid-exporter`` units and the hand-file
   helper ``/usr/local/sbin/adi-lg-hand-file``, and writes ``/var/lib/labgrid``; a sudoers rule
   limits it to exactly those. That user must be
   able to read the exporter units' ``EnvironmentFile=`` (usually
   ``/etc/default/labgrid-exporter``): systemd reads it as root, the agent does not.
3. ``systemctl daemon-reload && systemctl enable --now adi-lg-agent.timer``.

Applying managed boards also needs, on each exporter host:

- the per-board template unit ``/etc/systemd/system/labgrid-exporter@.service``, built from the
  host's own ``labgrid-exporter.service`` (same ``labgrid-exporter`` binary, ``User=`` and
  ``EnvironmentFile=`` lines), running
  ``labgrid-exporter -c ${LG_COORDINATOR} -n dut-%i /var/lib/labgrid/%i.yaml``;
- the directory ``/var/lib/labgrid``, owned by the agent's user;
- the hand-file helper ``/usr/local/sbin/adi-lg-hand-file``, which replaces only the config
  file named by ``labgrid-exporter.service`` (with the new text on stdin, keeping a ``.bak``);
- a sudoers rule that allows the agent's user exactly
  ``systemctl {enable,disable,start,stop,restart} labgrid-exporter*`` and that helper.

The lab's infra playbook ``deploy-labgrid-agent.yml`` installs all of these, writes the
coordinator login into ``agent.env``, and installs the agent itself; it never starts, stops or
restarts an exporter. The agent only enables, starts, restarts, stops and disables
``labgrid-exporter@<board>`` instances (and, during a switch or Stop managing, the host's
``labgrid-exporter.service``).

The timer runs it 2 minutes after boot and every 5 minutes after that.
