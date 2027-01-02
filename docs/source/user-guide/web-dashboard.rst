Web Dashboard
=============

The web dashboard provides a real-time view of the labgrid coordinator's state,
including exporters, places, resources, and reservations.

Access the dashboard at ``http://localhost:3000`` after starting the Docker
compose stack (see :doc:`coordinator`). Most pages are viewable without
signing in; acquiring/releasing places, creating reservations, opening a
console, viewing node deployments, and managing users require an account —
see :doc:`web-ui-auth`.

Dashboard Page
--------------

The main dashboard shows:

- **Summary cards**: Total places, acquired places, total resources, available
  resources
- **Exporter health grid**: A card for each connected exporter showing its
  resource groups and availability status (green/yellow/red badges)

.. image:: /_static/screenshots/dashboard.png
   :alt: Dashboard overview showing summary statistics and exporter health cards
   :width: 100%

Places Page
-----------

The places page provides full place management:

- **Table view**: Name, tags, match count, acquired by, and action buttons
- **Expandable rows**: Click a row to see full match patterns, acquired
  resources, aliases, and comments
- **Actions**: Acquire, Release for your own hold, delete; admins can force
  release a place held by someone else
- **Create Place**: Modal dialog for creating new places

.. image:: /_static/screenshots/places.png
   :alt: Places table with tags, match counts, and action buttons
   :width: 100%

Clicking a row expands the detail panel, showing match patterns and acquired
resources:

.. image:: /_static/screenshots/places-detail.png
   :alt: Place detail panel showing match patterns and acquired resources
   :width: 100%

When the API is connected to NetBox, the place page's sidebar also shows the board's
NetBox device: its rack and position, IP, and what its power and console are cabled to.
See :ref:`coordinator-netbox`.

.. _place-hold-limits:

Place Hold Limits
-----------------

A place that stays acquired past its hold limit is released automatically, so a
crashed CI job or a forgotten session cannot keep a board locked. The limit
applies to every holder: dashboard users, CI runners and command-line clients
such as ``labgrid-client``.

- **Default**: one limit for all places, shown on the Places page as
  *Default hold limit*. It starts at 8 hours.
- **Per place**: a place's detail page shows *Max hold* and whether it comes
  from the default or from that place. An override can be longer, shorter, or
  *No limit* for a rig that runs long soaks.
- **Countdown**: a held place shows how long it has been held and when it will
  be released, for example ``held 3h 12m · auto-release in 4h 48m``. The text
  turns orange in the last 15 minutes.

Only admins can change a limit. Values are *No limit* or between 30 minutes and
30 days. The API checks held places once a minute, so a release can follow the
limit by up to a minute. After the API restarts, a place that is already held
is timed from the coordinator's last change to it, which is the moment it was
acquired unless its tags, comment or matches were edited since.

Admins also get a **Force release** button on a held place (on its detail page
and in the Places table) to release it at once, whoever holds it. The request
names the hold the admin confirmed (holder and acquire time); if the place
changed hands in the meantime it is refused rather than releasing the new
holder.

A plain **Release** only works for the dashboard user who acquired the place.
Everyone else, admins included, has to use Force release, and a place held from
outside the dashboard (a CI runner, ``labgrid-client``) can only be released
that way. The same holder check applies to automatic releases: a place that was
released and acquired again just as its limit ran out is a new hold with a new
clock, and is left alone.

Both kinds of release are recorded in the :ref:`event log <dashboard-event-log>`:
``place_auto_released`` with the holder, the time held and the limit, and
``place_force_released`` with the admin who did it.

The starting default comes from ``LG_PLACE_MAX_HOLD_SECONDS`` (``28800``;
``0`` turns the limit off). It takes the same values as the dashboard, and the
API refuses to start with anything else. Once an admin saves a default in the dashboard,
the saved value is used instead.

Resources Page
--------------

The resources page shows all resources from all connected exporters:

- **Filterable table**: Exporter, group, class, name, availability, acquired by
- **Filter controls**: Dropdown filters for exporter and class, toggle for
  available-only
- **Real-time updates**: Resource availability changes are reflected immediately
  via WebSocket

.. image:: /_static/screenshots/resources.png
   :alt: Resource table with exporter, group, class, and availability filters
   :width: 100%

Reservations Page
-----------------

The reservations page manages resource reservations:

- **Table**: Token, owner, state, priority, filters, allocations
- **Create Reservation**: Modal form with tag-based filter configuration and
  priority setting
- **Cancel**: Cancel active reservations

.. image:: /_static/screenshots/reservations.png
   :alt: Reservation management page
   :width: 100%

Place Creation Wizard
----------------------

``/places/new`` walks through creating a place in four steps instead of a
single form:

1. **Name** - validated for format and checked for uniqueness
2. **Matches** - pick exporter resource groups/classes to match into the place
3. **Tags** - required tags (board location, carrier, daughter board) plus
   any custom tags, and an optional comment
4. **Review** - confirm before submitting

If a later step fails, the wizard rolls back the place it already created
so you don't end up with a half-configured place.

Topology Page
-------------

``/topology`` renders an interactive graph (exporters -> resource groups ->
places) showing which resources are matched into which places:

- Dashed edges are unmatched; solid/animated edges are live and acquired
- Filter by name (reflected in the URL as ``?focus=``), "Mine only", hide
  offline exporters, hide places with no live matches
- Clicking a node opens that exporter's or place's detail page

Statistics Page
----------------

``/statistics`` provides usage analytics over a selectable 7/30/90-day
window, across three tabs:

- **Overview**: 24h event count, average acquisition duration, busiest
  hour, most-used place, average uptime
- **Places**: session count and utilization per place
- **Resources**: per-exporter/resource uptime bars and online/offline hours

.. _dashboard-event-log:

Event Log
---------

``/events`` is a paginated audit log of coordinator activity - places
created/acquired/released/deleted (including automatic and forced releases, see
:ref:`place-hold-limits`), resources coming online/offline or being
acquired/released, and reservations created/cancelled. Filter by event
type; 50 events per page.

Console
-------

Opening a place's console resource (``/places/:name/console/:resource``)
gives a full-screen interactive terminal (xterm.js) over a WebSocket
connection to the resource's serial/console stream. Console sessions are
always recorded (see below); a Reconnect button re-establishes a dropped
connection.

The console belongs to the place hold it was opened under. You can open it
only while you hold the place through the dashboard, and only for a serial
port that place has acquired. It is closed when that hold ends: when you
release the place, when an admin force-releases it, or when its :ref:`hold
limit <place-hold-limits>` runs out. Acquire the place again to reconnect.

Recordings & Playback
----------------------

``/recordings`` lists every recorded console session (start time, place,
resource, duration, size, and end reason). Selecting one opens
``/recordings/:id``, which replays the session with the asciinema player.
Admins can delete recordings from the list.

.. _deployments-page:

Deployments Page
----------------

``/deployments`` (sign-in required) tracks setup for runner and exporter hosts.
Expand **Install an exporter** and copy the command to a terminal on the Linux
host connected to your device under test. Use your normal account with sudo
access on a systemd host. The Bash installer prepares Python, installs
``adi-lg`` from the coordinator, and runs ``adi-lg setup-exporter``.
That command prompts for the coordinator and exporter addresses and can
configure a serial DUT or use existing exporter YAML. On Debian and Ubuntu
it can build a compatible version of ser2net. On other Linux distributions,
install Python 3.10+ with venv support, libiio, and ser2net 4.6.1 or newer
for serial consoles before running the installer.
The installer creates a named systemd service. When it finishes, use the
dashboard to create a place for the new exporter resource group. See
:doc:`add-an-exporter-and-dut` for the place and console verification steps.
Existing resource YAML stays in place so relative template includes still
work. If a resource needs credentials, provide them in the service's optional
``/etc/labgrid/<exporter-name>.env`` file.

For progress reporting, enter the deployment token from the coordinator admin
when prompted. Use HTTPS when possible. The token is used only during setup.
OS installers and first-boot scripts can also post events directly
(see :ref:`coordinator-deployments`).
The page shows one row per reporting hostname:

- **Table**: hostname, attempt number, current stage, a status badge
  (in progress / succeeded / failed), a progress bar, first/last seen, and
  the latest error
- **Expandable rows**: click a row to see the node's IP and MAC addresses
  and its full event timeline, across all attempts

Stages advance ``installer_started`` (5%) → ``storage_configured`` (25%) →
``packages_installed`` (50%) → ``install_complete`` (75%) → ``first_boot``
(80%) → ``setup_started`` (90%) → ``runner_ready`` (100%); a ``failed``
event marks the node failed. The exporter installer reports ``exporter_ready``
at 100% after the service is active and its resources appear on the coordinator. Reinstalling a node starts a new attempt on the
same row. The page refreshes every 10 seconds.

Lab Agent Page
--------------

``/agent`` (admins only, from the account menu) shows the optional lab agent: tasks that a
local model runs daily or on demand to find configuration problems and clean up leftovers,
the fixes it proposes for approval, and a log of every run. See :doc:`coordinator-agent`.

Exporter Detail
----------------

``/exporters/:exporterName`` shows one exporter's resource groups, each
resource's class/availability/owner, and expandable connection parameters
(passwords are hidden). A sidebar lists places that reference the exporter
and any "orphan" resources - live resources not matched into any place -
with a link into the Topology page.

Help Page
---------

``/help`` is a static in-app reference: an explainer of how exporters,
resources, places, and matches fit together, a link into Topology, and a
step-by-step guide to writing exporter resource YAML, available resource
classes, validating configs, starting an exporter, and creating a place.

Real-Time Updates
-----------------

The dashboard connects to the API via WebSocket at ``/api/ws``. All state
changes from the coordinator (place updates, resource availability changes,
exporter connect/disconnect) are streamed to the browser in real time.

If the WebSocket connection drops, the dashboard automatically reconnects
after 3 seconds.

Color Mode
----------

The dashboard supports both light and dark modes. Toggle via the icon button
in the top-right header. The color scheme uses Analog Devices brand colors
(ADI blue ``#0071ba``) throughout.

.. image:: /_static/screenshots/dashboard-dark.png
   :alt: Dashboard in dark mode with ADI brand colors
   :width: 100%
