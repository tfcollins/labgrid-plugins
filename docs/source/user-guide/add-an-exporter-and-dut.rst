Add an Exporter and DUT
=======================

Use this quickstart when your lab already has a coordinator and you want to
connect one new device under test (DUT). The example publishes a serial console
from a Linux host and verifies that a Labgrid client can acquire the board and
read its console.

Get the coordinator's gRPC address (usually port ``20408``) and dashboard URL
from your lab admin. You need permission to create and acquire a place.

Install from the dashboard
--------------------------

Connect the DUT's serial adapter to the Linux host that will run the exporter.
You need systemd, sudo access, and network access from that host to both the
dashboard and the coordinator's gRPC address.

#. Sign in to the Labgrid dashboard and open **Deployments → Install an
   exporter**.
#. Select **Copy command** and paste it into a terminal on the exporter host
   as your regular user. The command uses ``curl … | bash`` with your dashboard's
   address already filled in. It installs the coordinator's version of
   ``adi-lg`` in a Python virtual environment and opens ``adi-lg setup-exporter``.
#. Enter the coordinator's gRPC address, a unique exporter name, and the
   hostname or IP that Labgrid clients can use to reach the exporter.
   For a new serial DUT, enter its device path, resource group, and baud
   rate. If you already have an exporter YAML, enter its absolute path instead.
#. Confirm the install. The installer enables and starts the systemd service
   and checks that the coordinator sees its resources. Enter a deployment
   token from your coordinator admin if you want progress on the Deployments page.

For this example, use exporter name ``bench-01`` and resource group
``ZCU102_AD9081``. For your own DUT, use the match pattern printed by the
installer. See :ref:`deployments-page` for platform requirements or
:ref:`manual-exporter-quickstart` for a foreground setup.

Create a place for the DUT
--------------------------

A **place** gives clients a name to acquire and locks its matching resources.
In the dashboard, open **Places → Create Place** and add the match pattern
printed by the installer. In this example, use ``bench-01/ZCU102_AD9081/*``.
Use the exact exporter name and case-sensitive resource group.

You can also use the CLI from a terminal with ``labgrid-client`` installed.
Set ``LG_COORDINATOR`` to the same gRPC address you used for the exporter.

.. code-block:: bash

   export LG_COORDINATOR=coordinator.example.org:20408
   labgrid-client -x "$LG_COORDINATOR" resources
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 create
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 \
       add-match 'bench-01/ZCU102_AD9081/*'
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 show

Verify and release it
---------------------

On the client, check for a serial console helper **before acquiring the place**:

.. code-block:: bash

   command -v microcom || command -v telnet

If neither command is found, install one before continuing. Labgrid prefers
``microcom`` and falls back to ``telnet``.

With the DUT powered and running, acquire the place and open the console. Look
for readable boot output or a login prompt. A running board may need Enter to
show its prompt. The command printed by ``labgrid-client`` identifies the helper:
use ``Ctrl-backslash`` by default in microcom, or ``Ctrl-]`` in telnet, then type
``quit`` at the helper's prompt. If acquisition succeeded, run ``release`` even
if the console failed to open, so someone else can use the place.

.. code-block:: bash

   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 acquire
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 console
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 release

If acquisition reports a missing remote resource, compare the place's match
with the ``resources`` output. If the resource is absent, check that the exporter
is still running and can reach the coordinator. If the console opens but text
is garbled, check the serial speed and adapter.

For another DUT on the same host, add a separate resource group and give it
its own place.

For automated boot or hardware CI, choose a boot strategy and its resource
template in :doc:`exporter-setup`. Then follow the place-tag and board-catalog
steps in :doc:`onboarding-a-lab-host`.

.. _manual-exporter-quickstart:

Manual exporter setup
---------------------

Prepare the exporter host
~~~~~~~~~~~~~~~~~~~~~~~~~

Connect the DUT's serial adapter to the host that will run the exporter. On that
host, find the adapter's stable device path and confirm the exporter user can
read and write it. Use the board's documented serial speed.

.. code-block:: bash

   ls -l /dev/serial/by-id/
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install labgrid-plugins
   ser2net -v

For serial consoles, use ``ser2net`` 4.6.1 or newer on the exporter's ``PATH``.
See :ref:`ser2net-install` for installation and the RFC2217 timeout workaround.

Publish the DUT's serial port
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Save this as ``resources.yaml`` on the exporter host. Replace the device path
with the one you found. ``ZCU102_AD9081`` is the resource group for this example.

.. code-block:: yaml

   ZCU102_AD9081:
     console:
       cls: RawSerialPort
       port: "/dev/serial/by-id/usb-YOUR_SERIAL_ADAPTER"
       speed: 115200

Replace ``coordinator.example.org`` with your coordinator's hostname. Choose an
exporter name unique to your lab, then keep this terminal open while you test.

.. code-block:: bash

   export LG_COORDINATOR=coordinator.example.org:20408
   labgrid-exporter -c "$LG_COORDINATOR" -n bench-01 resources.yaml

Keep the foreground exporter running while you create the place and check
the console. See :doc:`exporter-deployment` for manual service setup.
