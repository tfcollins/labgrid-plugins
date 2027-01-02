Coordinator Setup
=================

The labgrid coordinator provides centralized management of hardware resources
across multiple exporter hosts. The labgrid-plugins project includes a
Docker-based deployment of the coordinator, a REST/WebSocket API bridge, and a
web dashboard.

Architecture
------------

.. mermaid::

   graph LR
       subgraph Docker ["Docker Compose"]
           C[Coordinator<br/>gRPC :20408]
           A[API Server<br/>FastAPI :8000]
           W[Web Dashboard<br/>nginx :3000]
       end

       E1[Exporter Host 1] -->|gRPC ExporterStream| C
       E2[Exporter Host 2] -->|gRPC ExporterStream| C
       A -->|gRPC ClientStream| C
       W -->|/api proxy| A
       B[Browser] -->|HTTP + WebSocket| W

.. image:: /_static/screenshots/dashboard.png
   :alt: Coordinator web dashboard
   :width: 100%

The stack consists of three Docker services:

- **Coordinator**: The labgrid coordinator gRPC server. Tracks places,
  resources, exporters, and reservations. Persists state to a Docker volume.
- **API**: A FastAPI server that connects to the coordinator as a gRPC client,
  caches all state in memory, and exposes a REST + WebSocket API.
- **Web**: An nginx server hosting the React dashboard and proxying ``/api``
  requests to the API service.

Exporters run on physical hosts (not in Docker) and connect to the coordinator
over the network.

Prerequisites
-------------

- Docker and Docker Compose
- Network connectivity between exporter hosts and the coordinator

Quick Start
-----------

.. code-block:: bash

   cd coordinator
   docker compose up -d

This starts all three services:

- Coordinator at ``localhost:20408``
- API at ``localhost:8000``
- Web dashboard at ``http://localhost:3000``

Configuration
-------------

Copy ``.env.example`` to ``.env`` and adjust ports if needed:

.. code-block:: bash

   # coordinator/.env
   LG_COORDINATOR_PORT=20408
   API_PORT=8000
   WEB_PORT=3000

   # Optional: enables node-deployment reporting (see below)
   LG_DEPLOYMENT_TOKEN=<output of: openssl rand -hex 32>

.. _coordinator-deployments:

Node deployment tracking
~~~~~~~~~~~~~~~~~~~~~~~~

The API can record the progress of lab nodes (runner/exporter hosts) while
they are being installed, shown on the dashboard's Deployments page
(:doc:`web-dashboard`). Installers report each stage with
``POST /api/deployments/events``, authenticated by a shared bearer token
rather than a user session, so an unattended installer needs no account:

.. code-block:: bash

   curl -fsS -X POST http://<coordinator-host>:8000/api/deployments/events \
     -H "Authorization: Bearer $LG_DEPLOYMENT_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"event_id": "lab-host-04-packages-1",
          "hostname": "lab-host-04",
          "status": "packages_installed",
          "reported_at": "2026-10-27T15:04:05Z",
          "ip_addresses": ["10.0.0.44"],
          "mac_addresses": ["dc:a6:32:00:11:22"]}'

- ``status`` is one of ``installer_started``, ``storage_configured``,
  ``packages_installed``, ``install_complete``, ``first_boot``,
  ``setup_started``, ``runner_ready`` or ``exporter_ready`` (succeeded), or ``failed``; put the
  failure reason in the optional ``message`` (max 1024 characters).
- ``hostname`` is required and is normalized to lowercase. ``reported_at``
  defaults to the time the API receives the event; if given, it must carry a
  timezone. Up to 16 IP and 16 MAC addresses (``aa:bb:cc:dd:ee:ff`` form) may
  be attached.
- Retries are safe: an ``event_id`` already recorded for that host returns
  the original event instead of adding a duplicate.
- An ``installer_started`` event for a host that is past that stage begins a
  new **attempt** (a reinstall); other events update the current one. An event
  older than the host's current one is added to the timeline without changing
  the current stage.

The endpoint returns ``503`` while ``LG_DEPLOYMENT_TOKEN`` is unset and
``401`` for a missing or wrong token. Event history is kept in the API's
SQLite database alongside the place/resource history.

.. _coordinator-agent-env:

Lab agent
~~~~~~~~~

Set ``LG_AGENT_LLM_URL`` and ``LG_AGENT_LLM_MODEL`` in ``coordinator/.env`` to an
OpenAI-compatible endpoint with tool calling, and admins get a **Lab agent** page: scheduled
and on-demand tasks that check the lab's configuration and clean up leftovers, with every
risky fix waiting for approval. It is off while either value is unset, and every task starts
switched off.

.. code-block:: bash

   # coordinator/.env
   LG_AGENT_LLM_URL=http://llm.example.lan:8000/v1
   LG_AGENT_LLM_MODEL=<a model the endpoint lists under /v1/models>

   # Optional
   LG_AGENT_LLM_API_KEY=
   LG_AGENT_LLM_TIMEOUT_SECONDS=120
   LG_AGENT_MAX_STEPS=30
   LG_AGENT_RUN_TIMEOUT_SECONDS=900
   LG_AGENT_RUN_RETENTION_DAYS=30   # what the cleanup task prunes; 0 keeps everything
   LG_EVENT_RETENTION_DAYS=0
   LG_HEALTH_RUN_RETENTION_DAYS=0

See :doc:`coordinator-agent` for the tasks, what the agent may change, and its log.

.. _coordinator-netbox:

NetBox on the place page
~~~~~~~~~~~~~~~~~~~~~~~~

Set ``LG_NETBOX_URL`` and ``LG_NETBOX_TOKEN`` in ``coordinator/.env`` and each place's
detail page gains a **NetBox** section in its sidebar. It shows the NetBox device with the
same name as the place: its status, site, rack and position, type, primary IP, and what its
power and console ports are cabled to, with links into NetBox. :doc:`netbox-onboarding`
(``adi-lg netbox add-hardware``) registers each board under its place name, so boards added
that way match with no extra setup.

.. code-block:: bash

   # coordinator/.env
   LG_NETBOX_URL=https://netbox.example.com
   LG_NETBOX_TOKEN=<NetBox API token; read access is enough>

   # Optional
   LG_NETBOX_PUBLIC_URL=https://netbox.example.com  # links for browsers, if different
   LG_NETBOX_CA_BUNDLE=/path/in/api/container/ca.pem  # NetBox behind an internal CA
   LG_NETBOX_VERIFY=false                             # or skip certificate checks
   LG_NETBOX_CACHE_TTL_SECONDS=60

These are separate from the ``NETBOX_URL`` / ``NETBOX_TOKEN`` that ``add-hardware`` reads,
which needs a token that can write. The token can be a v1 token or a NetBox 4.5+ ``nbt_``
token.

The section is hidden while NetBox isn't configured. A place with no device of its name, or
with one of that name in more than one site, shows "No single NetBox device is named ...".
Lookups are cached for a minute. If NetBox can't be asked (unreachable, token rejected, CA
bundle unreadable), the last answer is shown if there is one; otherwise the section says
why ("NetBox lookup failed." and, for example, "NetBox rejected the API token (HTTP 403)"),
and the API log has the details. The page and the API itself never fail because of NetBox.

Connecting Exporters
--------------------

From any host with labgrid and the ADI plugins installed:

.. code-block:: bash

   labgrid-exporter -c <coordinator-host>:20408 -n my-exporter resources.yaml

Or set the environment variable:

.. code-block:: bash

   export LG_COORDINATOR=<coordinator-host>:20408
   labgrid-exporter -n my-exporter resources.yaml

See :doc:`exporter-setup` for resource YAML configuration details.

Testing Without Hardware
------------------------

A mock exporter is included for development and testing:

.. code-block:: bash

   cd coordinator
   docker compose up -d  # starts coordinator, api, web

   # Run the mock exporter (connects to coordinator)
   cd mock-exporter
   python mock_exporter.py -c localhost:20408

The mock exporter registers fake VCU118 and Raspberry Pi resources, allowing
you to test the full dashboard workflow without any hardware.

API Reference
-------------

The API server exposes the following endpoints:

**Health**

- ``GET /api/health`` - Coordinator connectivity status

**Places**

- ``GET /api/places`` - List all places
- ``GET /api/places/{name}`` - Get place details
- ``GET /api/places/{name}/netbox`` - The place's NetBox device, rack and cabling (see
  :ref:`coordinator-netbox`)
- ``POST /api/places`` - Create a place (body: ``{"name": "..."}``\ )
- ``DELETE /api/places/{name}`` - Delete a place
- ``POST /api/places/{name}/acquire`` - Acquire a place
- ``POST /api/places/{name}/release`` - Release a place
- ``PUT /api/places/{name}/tags`` - Set tags (body: ``{"tags": {...}}``\ )
- ``PUT /api/places/{name}/comment`` - Set comment
- ``POST /api/places/{name}/matches`` - Add resource match
- ``DELETE /api/places/{name}/matches`` - Remove resource match
- ``GET /api/places/{name}/env-yaml`` - Render a labgrid client env YAML for the
  place and return it as a downloadable ``application/x-yaml`` attachment. Query
  param ``tier`` (one of ``shell`` | ``drivers`` | ``boot``, default ``shell``)
  selects how much of the stack to emit; the ``boot`` tier resolves the place's
  boot strategy. Returns ``404`` for an unknown place and ``422`` for an invalid
  tier. Consumed by the ``hw-matrix-v2`` workflow's env-render step.

BootSelMap places
~~~~~~~~~~~~~~~~~

For ADSY1100 remote CI, tag each place with ``boot-strategy=BootSelMap`` and
``daughter-board=adsy1100-reva``, ``adsy1100-revb`` or ``adsy1100-revb1``.
The boot-tier endpoint generates the power driver from the actual matched
power resource, plus ``SerialDriver``, ``ADIShellDriver``, ``SSHDriver`` and
``BootSelMap``. Missing serial, SSH NetworkService or power resources return
HTTP 422. ADSY1100 places default to ``axi-ad9084-rx-hpc`` for JESD readiness.

Operators can set optional BootSelMap parameters on the place using the
``boot-strategy-params`` tag, whose value is a JSON object. This keeps board
configuration on the coordinator rather than in consumer workflows::

   labgrid-client -x <host>:20408 -p <place> set-tags \
     boot-strategy=BootSelMap \
     'boot-strategy-params={"ethernet_interface":"eth0","pre_load_commands":["echo prepare"]}'

Supported fields are ``reached_linux_marker``, ``ethernet_interface``,
``iio_jesd_driver_name``, ``iio_jesd_data_mode``, ``iio_jesd_link_mode_attr``,
``target_dut_folder``, ``selmap_boot_script_name`` and ``pre_load_commands``.
All are non-empty strings except ``pre_load_commands``, which is a list of
shell command strings. Invalid JSON, unknown keys or invalid values return
HTTP 422. Build-specific file paths come from the client's ``LG_SM_*``
environment variables, not these place tags.

**Matching / Catalog**

- ``GET /api/match`` - Decide whether a part can be satisfied by a live board and
  how to provision it. Query params: ``part`` (required, e.g. ``adrv9002``),
  ``carrier`` (optional FPGA carrier), ``bootfile`` (optional image/version pin),
  and ``mode`` (``uri`` | ``flash``, default ``uri``). It only decides
  satisfiability and returns the provisioning plan; it never acquires or
  reserves. Consumed by the ``hw-request``, ``noos-hw-request``, and
  ``hw-matrix-v2`` workflows. Returns a ``MatchResult``:

  .. code-block:: json

     {
       "satisfiable": true,
       "reservation_filter": {"daughter-board": "adrv9002"},
       "image": "2023_R2_P1",
       "strategy": "BootFPGASoC",
       "place": "my-zcu102",
       "runner": "hw-runner-1",
       "flash": null,
       "reason": null
     }

  ``satisfiable`` is ``false`` (with a ``reason``) for an unknown part, a part
  with no ``flash`` support in ``mode=flash``, an invalid carrier, or no live
  place. ``place`` / ``runner`` are an informational free candidate; ``flash``
  carries the no-os flash metadata only when ``mode=flash``.

  A part the catalog lists on more than one carrier (``ad9081``: ``zcu102`` and
  ``vpk180``) is matched on its **first** listed carrier when no ``carrier`` is
  given, and ``reservation_filter`` then carries that carrier. Each carrier is a
  different boot set and test target, so a carrier-less request never falls
  through to another carrier's place. Pass ``carrier`` to request a different one.

- ``GET /api/catalog`` - Return the board catalog (``part`` -> default image,
  aliases, optional ``flash`` block, and valid carriers). Consumed by the
  ``request-matrix`` discovery step.

  .. code-block:: json

     {
       "boards": {
         "adrv9002": {
           "image": "2023_R2_P1",
           "aliases": [],
           "flash": null,
           "carriers": {"zcu102": {}}
         }
       }
     }

**Resources**

- ``GET /api/resources`` - List all resources (filters: ``?exporter=``, ``?cls=``, ``?avail=``\ )
- ``GET /api/exporters`` - List exporters with grouped resources

**Reservations**

- ``GET /api/reservations`` - List all reservations
- ``POST /api/reservations`` - Create reservation
- ``DELETE /api/reservations/{token}`` - Cancel reservation
- ``POST /api/reservations/{token}/poll`` - Poll reservation status

**Auth**

- ``POST /api/auth/bootstrap`` - One-time creation of the first admin account
  (body: ``{"token": "...", "username": "...", "password": "..."}``\ ). Only
  works while zero users exist; see :doc:`web-ui-auth`.
- ``POST /api/auth/login`` - Local username/password login (body:
  ``{"username": "...", "password": "..."}``\ ). Sets the session cookie.
- ``POST /api/auth/logout`` - Clear the session
- ``GET /api/auth/me`` - Current authenticated user (``{"username": "...", "role": "..."}``\ )
- ``GET /api/auth/oidc/login`` - Redirect to the configured OIDC provider (``404`` if OIDC is disabled)
- ``GET /api/auth/oidc/callback`` - OIDC redirect target; exchanges the code and sets the session cookie

**Users** (admin role required)

- ``GET /api/users`` - List all users
- ``POST /api/users`` - Create a user (body: ``{"username": "...", "password": "...", "role": "admin"|"user"}``\ )
- ``DELETE /api/users/{user_id}`` - Delete a user
- ``PUT /api/users/{user_id}/password`` - Set a user's password
- ``PUT /api/users/{user_id}/role`` - Change a user's role
- ``PUT /api/users/{user_id}/disabled`` - Enable/disable a user

See :doc:`web-ui-auth` for the full authentication and user-management guide.

**Deployments**

- ``POST /api/deployments/events`` - Record an installer event. Authenticated
  with ``Authorization: Bearer <LG_DEPLOYMENT_TOKEN>``, not a session; see
  :ref:`coordinator-deployments`.
- ``GET /api/deployments`` - List tracked nodes with their current stage,
  status, progress, and errors (login required)
- ``GET /api/deployments/{hostname}`` - One node, including its timeline
  (login required)
- ``GET /api/deployments/{hostname}/history`` - The node's event timeline only
  (login required)

**WebSocket**

- ``WS /api/ws`` - Real-time updates. On connect, receives full state snapshot.
  Subsequent messages are incremental updates:

  .. code-block:: text

     {"type": "place_update", "data": {...}}
     {"type": "resource_delete", "data": {"exporter": "...", "group": "...", "name": "..."}}
