NetBox Agent
============

``adi-lg agent once`` is a report-only agent that runs on each exporter host. It compares what
NetBox says each board should be with what the host actually runs, and posts the result to
NetBox, where it shows as check results and proposed changes. It never changes anything on the
host, the coordinator or in NetBox by itself: a person applies a proposal in the NetBox UI.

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
- **The coordinator** (open ``GET /api/places``, ``/api/resources``, ``/api/catalog``; no login).
  ``LG_COORDINATOR`` is the coordinator's gRPC address, the same one the exporter uses
  (``10.0.0.41:20408``); the agent reads the REST API on that host's port 8000, or at
  ``ADI_LG_API`` / ``LG_API`` when set.

A board is a coordinator place whose matches point at an exporter this host runs, plus any
board NetBox lists for this host. The board name is the place name, which must equal the
NetBox device name.

What it posts
-------------

One report per run to ``/api/plugins/dut/agent/report/``: the host hardware, the exporter
configs (path, exporter name, groups), two check levels per board (the records agree; the
hardware is present) and proposed fixes. Any value whose key looks like a password, token,
secret, credential or API key is replaced with ``<redacted>`` before it leaves the host, and
NetBox redacts again. Redaction is by key only: a secret embedded in a URL or a command string
under a key that does not look secret is not caught, so keep secrets in ``{{ env[...] }}``
placeholders or under secret-named keys. If one board fails (including a 5xx from NetBox for
its spec), only that board is reported ``unknown``.

``adi-lg agent once --dry-run`` prints the report as JSON instead of posting it. After posting
it prints one summary line, including how many checks NetBox stored or skipped and how many
entries it rejected (each rejection is also logged as a warning).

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
    ``EnvironmentFile=`` is not readable by the agent's user, or it uses ``%i``. The line names
    the unit and the file, never their contents; that unit's boards are not matched.

Install
-------

On the exporter host, with labgrid-plugins installed in a virtualenv:

1. Copy ``exporter_configs/agent/agent.env.example`` to ``/etc/labgrid/agent.env`` (mode 0600)
   and fill in ``NETBOX_URL``, ``NETBOX_TOKEN``, ``LG_COORDINATOR`` (the gRPC address) and
   ``LG_EXPORTER_CONFIGS``. ``LG_EXPORTER_CONFIGS`` is required under systemd: it is the
   ``exporter_configs`` directory of a labgrid-plugins checkout (for example
   ``/home/<user>/labgrid/agent-src/exporter_configs``), and the service runs in ``/``, where
   the default search finds nothing. Set ``AGENT_HOST_DEVICE`` (default ``AGENT_HOST``, which
   defaults to the short hostname) to the host's NetBox device name: it must match that name
   for NetBox's Hosts page to link the host.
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

The timer runs it 2 minutes after boot and every 5 minutes after that.
