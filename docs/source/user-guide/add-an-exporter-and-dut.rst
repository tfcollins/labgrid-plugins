Add an Exporter and DUT
=======================

Use this quickstart when your lab already has a coordinator and you want to
connect one new device under test (DUT). The example publishes a serial console
from a Linux host and verifies that a Labgrid client can acquire the board and
read its console.

Get the coordinator's gRPC address (usually port ``20408``) and dashboard URL
from your lab admin. You need permission to create and acquire a place.

1. Prepare the exporter host
----------------------------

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

2. Publish the DUT's serial port
--------------------------------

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

3. Create a place for the DUT
-----------------------------

A **place** gives clients a name to acquire and locks the resources matched to
that name. Use a second terminal with ``labgrid-client`` installed and the same
``LG_COORDINATOR`` value. First check that the resource appears with the expected
exporter and group:

.. code-block:: bash

   labgrid-client -x "$LG_COORDINATOR" resources
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 create
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 \
       add-match 'bench-01/ZCU102_AD9081/*'
   labgrid-client -x "$LG_COORDINATOR" -p zcu102-ad9081-bench01 show

Use the exact exporter name and case-sensitive group name shown by
``resources``. You can also create the place and add the match from
**Places → Create Place** in the :doc:`web-dashboard`.

4. Verify and release it
------------------------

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

Keep the exporter running after verification. Use :doc:`exporter-deployment` for
long-running hosting. For another DUT on the same host, add a separate resource
group and give it its own place.

For automated boot or hardware CI, choose a boot strategy and its resource
template in :doc:`exporter-setup`. Then follow the place-tag and board-catalog
steps in :doc:`onboarding-a-lab-host`.
