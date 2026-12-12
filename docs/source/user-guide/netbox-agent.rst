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
- **NetBox**: the board spec (``/api/plugins/dut/specs/<name>/``), the setups, and the boards
  whose exporter host is this host's device.
- **The coordinator** (open ``GET /api/places``, ``/api/resources``, ``/api/catalog``; no login).
  If it cannot be reached the report is still sent, with the items that need it marked
  ``unknown``.

A board is a coordinator place whose matches point at an exporter this host runs, plus any
board NetBox lists for this host. The board name is the place name, which must equal the
NetBox device name.

What it posts
-------------

One report per run to ``/api/plugins/dut/agent/report/``: the host hardware, the exporter
configs (path, exporter name, groups), two check levels per board (the records agree; the
hardware is present) and proposed fixes. Any value whose key looks like a password, token,
secret, credential or API key is replaced with ``<redacted>`` before it leaves the host, and
NetBox redacts again. If one board fails, only that board is reported ``unknown``.

``adi-lg agent once --dry-run`` prints the report as JSON instead of posting it. If NetBox is
down the command prints one line and exits 1.

Install
-------

On the exporter host, with labgrid-plugins installed in a virtualenv:

1. Copy ``exporter_configs/agent/agent.env.example`` to ``/etc/labgrid/agent.env`` (mode 0600)
   and fill in ``NETBOX_URL``, ``NETBOX_TOKEN`` and ``LG_COORDINATOR``. Set
   ``AGENT_HOST_DEVICE`` (default ``AGENT_HOST``, which defaults to the short hostname) to the
   host's NetBox device name: it must match that name for NetBox's Hosts page to link the host.
2. Copy ``adi-lg-agent.service`` and ``adi-lg-agent.timer`` to ``/etc/systemd/system``. Set
   ``User=`` to the account that owns the exporter configs and ``ExecStart=`` to
   ``<venv>/bin/adi-lg agent once``.
3. ``systemctl daemon-reload && systemctl enable --now adi-lg-agent.timer``.

The timer runs it 2 minutes after boot and every 5 minutes after that.
