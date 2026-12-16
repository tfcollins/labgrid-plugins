Using Drivers
=============

Drivers provide low-level hardware control and protocol implementations. They bind to resources
and expose protocols that can be used by strategies or tests.

Before placing a driver on a remote lab, read :doc:`access-topology`.  Its
matrix distinguishes drivers which actually relocate work to an exporter from
drivers which still originate LAN connections or services on the client.

Overview
--------

Drivers in labgrid-plugins:

- Control hardware devices via serial, network, or USB interfaces
- Implement standardized protocols for interoperability (PowerProtocol, CommandProtocol, etc.)
- Are activated/deactivated explicitly by strategies or tests
- Provide high-level methods abstracting hardware complexity

The plugin provides sixteen drivers across these hardware-control scenarios:

- **Power Drivers**: Control device power via smart outlets and PDUs (APC, VeSync,
  CyberPower, Home Assistant, TP-Link Kasa)
- **Shell Driver**: Execute commands and transfer files via serial console or SSH
- **Storage Drivers**: Mount and manage SD card filesystems
- **Kuiper Driver**: Download and extract ADI Kuiper Linux releases
- **Cloudsmith Driver**: Download boot artifacts from a Cloudsmith repo
- **FPGA Programming Drivers**: Program FPGAs and load ELFs over JTAG with ``xsdb`` or
  openFPGALoader
- **Network Driver**: Serve boot files over TFTP
- **Software Provisioning Driver**: Install packages and build/test software on a DUT
- **Tick Runtime Drivers**: Deploy the Tick IP onto a booted board (see :doc:`tick`)

Driver Lifecycle
----------------

Drivers follow an explicit activation pattern:

.. code-block:: python

    # Get driver reference from target
    driver = target.get_driver("DriverName")

    # Activate driver (calls on_activate(), initializes connections)
    target.activate(driver)

    # Use driver methods
    driver.method()

    # Deactivate when done (calls on_deactivate(), closes connections)
    target.deactivate(driver)

Or within a strategy context (automatic activation):

.. code-block:: python

    # Strategies handle activation/deactivation automatically
    strategy = target.get_driver("BootFPGASoC")
    strategy.transition("shell")

Network Drivers
---------------

TFTPServerDriver
~~~~~~~~~~~~~~~~

**Purpose**: Hosting a TFTP server to serve boot files (kernel images, device trees) to targets (e.g. U-Boot).

**Required Resource**: TFTPServerResource

**Bindings**: None

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              TFTPServerResource:
                cls: TFTPServerResource
                address: '10.0.0.1'           # IP address of the host interface
                port: 3069                    # Port to bind (default: 3069)
                root: '/var/lib/tftpboot'     # Root directory for serving files

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  TFTPServerDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  TFTPServerResource:
                    address: '10.0.0.1'           # IP address of the host interface
                    port: 3069                    # Port to bind (default: 3069)
                    root: '/var/lib/tftpboot'     # Root directory for serving files
                drivers:
                  TFTPServerDriver: {}

**Key Parameters**

- **address** (optional, default ``auto``): Host interface address. ``auto`` selects the
  source address used to reach the target.
- **port** (optional): UDP port to listen on. Defaults to **3069**. ``0`` binds an
  OS-assigned free port; ``get_server_port()`` returns the port actually bound, so
  strategies that hand it to U-Boot (``BootFPGASoCTFTP`` via ``tftpdstport``) work
  unchanged and several servers can run on one host without colliding.
- **root** (optional): Local directory to serve files from. Defaults to ``/var/lib/tftpboot``.

**Port Forwarding (Non-Root Usage)**

Standard TFTP uses port **69**. However, binding to ports below 1024 requires root privileges.
The driver defaults to port **3069** to allow running as a standard user.

Since U-Boot often defaults to port 69, you must configure a port redirection rule on the host machine using ``iptables`` to forward traffic from port 69 to 3069.

**Setup (Run once on Host):**

.. code-block:: bash

    # Redirect UDP port 69 to 3069
    sudo iptables -t nat -A PREROUTING -p udp --dport 69 -j REDIRECT --to-port 3069

**Cleanup (To remove the rule):**

.. code-block:: bash

    sudo iptables -t nat -D PREROUTING -p udp --dport 69 -j REDIRECT --to-port 3069

**Methods**

.. code-block:: python

    tftp = target.get_driver("TFTPServerDriver")
    target.activate(tftp) # Starts the server thread

    # The server runs in the background serving files from the configured 'root' directory.
    # It handles RRQ (Read Request) operations compliant with RFC 1350.

    target.deactivate(tftp) # Stops the server thread

**Usage Example**

Used within the ``BootFPGASoCTFTP`` strategy to serve boot files:

.. code-block:: python

    strategy = target.get_driver("BootFPGASoCTFTP")

    # The strategy automatically:
    # 1. Activates the TFTPServerDriver
    # 2. Configures U-Boot environment (serverip, tftpport)
    # 3. Copies necessary files (Image, system.dtb) to the TFTP root
    # 4. Triggers the TFTP boot command on the target

    strategy.transition("booted")

**Troubleshooting**

- **Permission Denied (Bind)**: Ensure you are not trying to bind to port 69 directly without root. Use port 3069 and iptables.
- **Timeout**: Check firewall settings (``ufw``). Ensure the target can ping the host IP.
- **File Not Found**: Verify the file exists in the ``root`` directory specified in configuration.

Power Control Drivers
---------------------

APCDriver
~~~~~~~~~

**Purpose**: Control devices via APC PDUs over SNMP

**Required Resource**: APCOutlet

**Bindings**: Implements ``PowerProtocol`` and ``PowerResetMixin``

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              APCOutlet:
                cls: APCOutlet
                address: '192.168.1.50'
                outlet: 1
                delay: 5.0

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              test_device:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  APCDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              test_device:
                resources:
                  APCOutlet:
                    address: '192.168.1.50'
                    outlet: 1
                    delay: 5.0

                drivers:
                  APCDriver: {}

**Key Parameters**

- **address** (required): IP address or hostname of the APC PDU
- **outlet** (required): Outlet number to control on the PDU
- **delay** (default=5.0): Delay in seconds between power off and on during reset/cycle

**Methods**

.. code-block:: python

    power = target.get_driver("APCDriver")
    target.activate(power)

    power.on()
    power.off()
    power.cycle()
    power.reset()

**Notes**

- Uses SNMP to issue outlet control commands to the configured APC PDU
- ``APCPdu.get_outlet_status()`` reads a single outlet's current status code
- The driver uses the configured outlet from ``APCOutlet``; it does not fan out to multiple outlets

VesyncPowerDriver
~~~~~~~~~~~~~~~~~

**Purpose**: Control devices via VeSync smart outlets (WiFi-based network power switches)

**Required Resource**: VesyncOutlet

**Bindings**: Implements ``PowerProtocol`` and ``PowerResetMixin``

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              VesyncOutlet:
                cls: VesyncOutlet
                outlet_names: 'My Test Device,Lab Bench Power'
                username: 'your_email@example.com'
                password: 'your_password'
                delay: 5.0  # Seconds to wait between off/on during cycle

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              test_device:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  VesyncPowerDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              test_device:
                resources:
                  VesyncOutlet:
                    outlet_names: 'My Test Device,Lab Bench Power'
                    username: 'your_email@example.com'
                    password: 'your_password'
                    delay: 5.0  # Seconds to wait between off/on during cycle

                drivers:
                  VesyncPowerDriver: {}

**Key Parameters**

- **outlet_names** (required): Comma-separated list of outlet device names as they appear in VeSync mobile app
- **username** (required): VeSync account email address
- **password** (required): VeSync account password
- **delay** (default=5.0): Delay in seconds between power off and on during reset/cycle

**Methods**

.. code-block:: python

    power = target.get_driver("VesyncPowerDriver")
    target.activate(power)

    # Basic control
    power.on()              # Turn on all configured outlets
    power.off()             # Turn off all outlets
    power.cycle()           # Power cycle: off → wait → on (uses delay parameter)
    power.reset()           # Same as cycle()

    # Query state
    is_on = power.get()     # Returns True if all outlets are on

**Usage Examples**

Simple power cycling:

.. code-block:: python

    power = target.get_driver("VesyncPowerDriver")
    target.activate(power)

    power.off()
    time.sleep(2)
    power.on()

    target.deactivate(power)

Multiple outlets:

.. code-block:: python

    # This config powers three devices together
    # outlets: 'Device 1,Device 2,Device 3'

    power.on()   # All three outlets turn on
    power.off()  # All three outlets turn off

**Troubleshooting**

- **"Outlet not found"**: Verify outlet names match exactly what appears in VeSync app (case-sensitive)
- **"Failed to login"**: Check VeSync credentials are correct
- **"No outlets found"**: Ensure outlets are added to VeSync account via mobile app first

**Notes**

- Requires internet connection and VeSync account
- Outlets must be preconfigured in VeSync mobile application
- Supports multiple outlets controlled simultaneously
- Delay should be tuned based on device power-up requirements

CyberPowerDriver
~~~~~~~~~~~~~~~~

**Purpose**: Control devices via CyberPower PDU using SNMP protocol

**Required Resource**: CyberPowerOutlet

**Bindings**: Implements ``PowerProtocol`` and ``PowerResetMixin``

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              CyberPowerOutlet:
                cls: CyberPowerOutlet
                address: '192.168.1.100'    # PDU IP address or hostname
                outlet: 3                    # Outlet number (1-8 for most models)
                delay: 3.0                   # Seconds between off/on

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              lab_device:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  CyberPowerDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              lab_device:
                resources:
                  CyberPowerOutlet:
                    address: '192.168.1.100'    # PDU IP address or hostname
                    outlet: 3                    # Outlet number (1-8 for most models)
                    delay: 3.0                   # Seconds between off/on

                drivers:
                  CyberPowerDriver: {}

**Key Parameters**

- **address** (required): IP address or hostname of the PDU
- **outlet** (required): Outlet number to control (typically 1-8, check your PDU model)
- **delay** (default=5.0): Delay in seconds for power cycling

**Methods**

.. code-block:: python

    power = target.get_driver("CyberPowerDriver")
    target.activate(power)

    power.on()      # Turn on outlet
    power.off()     # Turn off outlet
    power.cycle()   # Power cycle
    power.reset()   # Same as cycle()

**Usage Example**

.. code-block:: python

    power = target.get_driver("CyberPowerDriver")
    target.activate(power)

    print("Powering off device...")
    power.off()
    time.sleep(1)

    print("Powering on device...")
    power.on()
    time.sleep(5)  # Wait for device to boot

    target.deactivate(power)

**Supported Models**

- PDU15SWHVIEC8FNET
- Other CyberPower PDUs with SNMP support (may need adjustments)

**Implementation Notes**

- Uses SNMP "private" community string
- Compatible with both pysnmp < 7.0.0 (async) and >= 7.0.0 (sync) APIs
- Automatically detects and uses appropriate API version
- Requires network access to PDU IP address

**Troubleshooting**

- **Timeout/No response**: Check network connectivity to PDU, verify IP address
- **Access denied**: Confirm SNMP community string is "private" (standard for CyberPower)
- **Outlet out of range**: Verify outlet number (typically 1-8, check your PDU documentation)

HomeAssistantPowerDriver
~~~~~~~~~~~~~~~~~~~~~~~~

**Purpose**: Control devices via a Home Assistant switch/outlet entity using the Home Assistant REST API.

**Required Resource**: HomeAssistantOutlet

**Bindings**: Implements ``PowerProtocol`` and ``PowerResetMixin``

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              HomeAssistantOutlet:
                cls: HomeAssistantOutlet
                url: 'http://homeassistant.local:8123'
                token: 'eyJhbGciOiJI...'             # Long-lived access token
                entity_id: 'switch.lab_outlet_1'
                delay: 5.0

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              lab_device:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  HomeAssistantPowerDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              lab_device:
                resources:
                  HomeAssistantOutlet:
                    url: 'http://homeassistant.local:8123'
                    token: 'eyJhbGciOiJI...'             # Long-lived access token
                    entity_id: 'switch.lab_outlet_1'
                    delay: 5.0

                drivers:
                  HomeAssistantPowerDriver: {}

**Key Parameters** (on ``HomeAssistantOutlet``)

- **url** (required): Base URL of the Home Assistant instance (no trailing slash required)
- **token** (required): Long-lived access token with permission to call ``turn_on`` / ``turn_off`` services
- **entity_id** (required): Entity ID of the switch to control. The domain prefix (``switch``, ``light``, etc.) selects the service endpoint.
- **delay** (default=5.0): Seconds between power off and power on during ``cycle``/``reset``

**Methods**

.. code-block:: python

    power = target.get_driver("HomeAssistantPowerDriver")
    target.activate(power)

    power.on()              # POST /api/services/<domain>/turn_on
    power.off()             # POST /api/services/<domain>/turn_off
    power.cycle()           # off → sleep(delay) → on
    power.reset()           # same as cycle()

    is_on = power.get()     # Reads /api/states/<entity_id>; True if state == 'on'

**Usage Example**

.. code-block:: python

    power = target.get_driver("HomeAssistantPowerDriver")
    target.activate(power)

    power.off()
    time.sleep(1)
    power.on()

    target.deactivate(power)

**Creating a Long-Lived Access Token**

In the Home Assistant web UI: user profile → *Security* → *Long-Lived Access Tokens* → *Create Token*. Treat the token like a password; store it outside version control.

**Troubleshooting**

- **401 Unauthorized**: Token missing or expired. Regenerate it.
- **Connection refused / timeout**: Verify ``url`` is reachable from the host and that the Home Assistant API is enabled.
- **404 on entity**: Confirm ``entity_id`` with *Developer Tools → States* in the UI; the domain prefix must match (``switch.*`` vs ``light.*``).

.. _kasapowerdriver:

KasaPowerDriver
~~~~~~~~~~~~~~~

**Purpose**: Control a TP-Link Kasa smart plug or power strip over the local network with
``python-kasa`` (no cloud round-trip). Install the ``kasa`` extra
(``pip install -e ".[kasa]"``) on whichever host talks to the device: the exporter for a
``RemotePlace``, or the client for a local ``KasaOutlet`` (see :doc:`access-topology`). The
driver registers without it, so a client that only drives remote places doesn't need it.

**Required Resource**: KasaOutlet

**Bindings**: Implements ``PowerProtocol`` and ``PowerResetMixin``

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              KasaOutlet:
                cls: KasaOutlet
                host: '192.168.1.60'
                outlets: 'Bench DUT'               # strip socket alias or 0-based index
                delay: 5.0

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              lab_device:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  KasaPowerDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              lab_device:
                resources:
                  KasaOutlet:
                    host: '192.168.1.60'
                    outlets: 'Bench DUT'
                    delay: 5.0
                drivers:
                  KasaPowerDriver: {}

**Key Parameters** (on ``KasaOutlet``)

- **host** (required): IP address or hostname of the plug or strip
- **outlets** (optional): Comma-separated strip sockets to control, each a 0-based index or
  a socket alias. Unset controls a single plug, or every socket of a strip together.
- **username** / **password** (optional): TP-Link account credentials. Newer devices
  (KLAP/SMART protocol) need them even for local control; legacy devices do not. Default to
  the ``KASA_USERNAME`` / ``KASA_PASSWORD`` environment variables.
- **delay** (default=5.0): Seconds between power off and power on during ``cycle``/``reset``

**Methods**

.. code-block:: python

    power = target.get_driver("KasaPowerDriver")
    target.activate(power)

    power.on()
    power.off()
    power.cycle()           # off → sleep(delay) → on
    is_on = power.get()

Each call connects to the device, acts on the selected sockets, and disconnects, so there is
no long-lived connection to go stale.

**Troubleshooting**

- **Authentication failure**: The device uses the newer protocol; set ``username`` /
  ``password`` (or ``KASA_USERNAME`` / ``KASA_PASSWORD``) to the TP-Link account it is
  registered to.
- **"python-kasa is required to control a local KasaOutlet"**: the client is driving a local
  outlet without ``python-kasa``. Install the ``kasa`` extra on the client, or use a
  ``RemotePlace`` so the exporter talks to the device.

Shell and File Transfer Driver
------------------------------

ADIShellDriver
~~~~~~~~~~~~~~

**Purpose**: Execute commands and transfer files on target device via serial console with optional SSH

**Bindings**: Implements ``CommandProtocol``, ``ConsoleProtocol``, ``FileTransferProtocol``

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              RawSerialPort:
                cls: RawSerialPort
                port: '/dev/ttyUSB0'
                speed: 115200

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  SerialDriver: {}
                  ADIShellDriver:
                    prompt: 'root@analog:.*#'              # Regex matching shell prompt
                    login_prompt: 'login:'                 # Regex matching login prompt
                    username: 'root'                       # Login username
                    password: 'analog'                     # Login password
                    login_timeout: 60                      # Seconds to wait for login
                    console_ready: 'Press ENTER'           # Optional: marker before login
                    await_login_timeout: 5                 # Seconds to detect login requirement
                    keyfile: 'keys/id_rsa.pub'             # Optional: SSH key to inject

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RawSerialPort:
                    port: '/dev/ttyUSB0'
                    speed: 115200
                drivers:
                  SerialDriver: {}
                  ADIShellDriver:
                    prompt: 'root@analog:.*#'              # Regex matching shell prompt
                    login_prompt: 'login:'                 # Regex matching login prompt
                    username: 'root'                       # Login username
                    password: 'analog'                     # Login password
                    login_timeout: 60                      # Seconds to wait for login
                    console_ready: 'Press ENTER'           # Optional: marker before login
                    await_login_timeout: 5                 # Seconds to detect login requirement
                    keyfile: 'keys/id_rsa.pub'             # Optional: SSH key to inject

**Key Parameters**

- **prompt** (required): Regex pattern matching the shell prompt after login
- **login_prompt** (required): Regex pattern matching login prompt
- **username** (required): Login username
- **password** (optional, default ``None``): Login password
- **login_timeout** (optional, default ``60``): Maximum seconds to wait for login completion
- **console_ready** (optional): Marker string to wait for before attempting login
- **keyfile** (optional): Path to SSH public key to inject into device
- **await_login_timeout** (optional, default ``2``): Seconds to detect whether login is needed
- **post_login_settle_time** (optional, default ``0``): Delay after successful login

**Methods**

.. code-block:: python

    shell = target.get_driver("ADIShellDriver")
    target.activate(shell)

    # Command execution
    output = shell.run("uname -a")                  # Execute command, return output
    shell.run("mkdir -p /tmp/test")                 # Command without capture

    # File transfer via XMODEM (binary safe)
    shell.put("/local/file.bin", "/tmp/file.bin")  # Upload to device
    shell.get("/tmp/output.log", "/local/log.txt")  # Download from device

    # Advanced
    shell.put_bytes(binary_data, "/tmp/data.bin")  # Upload binary data
    data = shell.get_bytes("/tmp/data.bin")        # Download as binary

    # Query device networking
    ips = shell.get_ip_addresses()                 # Returns dict of interfaces

    # Deactivate
    target.deactivate(shell)

**Usage Examples**

Basic command execution:

.. code-block:: python

    shell = target.get_driver("ADIShellDriver")
    target.activate(shell)

    # Get kernel version
    kernel = shell.run("uname -r").strip()
    print(f"Kernel: {kernel}")

    # List IIO devices
    iio_devices = shell.run("iio_info -s")
    print(f"IIO Devices:\n{iio_devices}")

    target.deactivate(shell)

File upload and execution:

.. code-block:: python

    # Upload script
    shell.put("/local/test_script.sh", "/tmp/test.sh")
    shell.run("chmod +x /tmp/test.sh")

    # Run script and capture output
    result = shell.run("/tmp/test.sh")
    print(result)

SSH key injection for passwordless access:

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              RawSerialPort:
                cls: RawSerialPort
                port: '/dev/ttyUSB0'
                speed: 115200

        ``target.yaml`` (on client):

        .. code-block:: yaml

            # Config with SSH key
            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  SerialDriver: {}
                  ADIShellDriver:
                    prompt: 'root@.*#'
                    login_prompt: 'login:'
                    username: 'root'
                    password: 'analog'
                    keyfile: 'keys/id_rsa.pub'    # Public key to inject

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            # Config with SSH key
            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RawSerialPort:
                    port: '/dev/ttyUSB0'
                    speed: 115200
                drivers:
                  SerialDriver: {}
                  ADIShellDriver:
                    prompt: 'root@.*#'
                    login_prompt: 'login:'
                    username: 'root'
                    password: 'analog'
                    keyfile: 'keys/id_rsa.pub'    # Public key to inject

.. code-block:: bash

    # After driver activation with keyfile configured:
    # 1. Logs in with password
    # 2. Creates /root/.ssh directory
    # 3. Copies your public key to /root/.ssh/authorized_keys
    # 4. Sets correct permissions (700, 600)

    # Afterwards, SSH access works without password
    ssh root@device

**Features**

- Automatic login handling with regex prompt matching
- XMODEM binary-safe file transfer protocol
- SSH public key injection for passwordless access
- Command execution with output capture
- IP address detection for network interfaces
- Console ready detection for handling boot prompts

**Troubleshooting**

- **Timeout during login**: Increase ``login_timeout``, check serial connection
- **Wrong prompt regex**: Test regex against actual device prompt
- **File transfer hangs**: Ensure XMODEM support on device
- **SSH key injection fails**: Check file permissions and SSH directory

**Notes**

- Requires active serial console connection
- Uses XMODEM for file transfer (add binary protocol support if needed)
- Regex patterns are Python regex, test with actual device output
- Login is automatic on driver activation

Storage Management Drivers
--------------------------

MassStorageDriver
~~~~~~~~~~~~~~~~~

**Purpose**: Mount USB mass storage devices and manage file updates (typically SD cards via USB mux)

**Required Resource**: MassStorageDevice

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              MassStorageDevice:
                cls: MassStorageDevice
                path: '/dev/disk/by-partuuid/0123-4567'
                use_with_sdmux: true

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  MassStorageDriver:
                    partition: '1'
                    mount_label: 'lg_mass_storage'

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  MassStorageDevice:
                    path: '/dev/disk/by-partuuid/0123-4567'
                    use_with_sdmux: true
                drivers:
                  MassStorageDriver:
                    partition: '1'
                    mount_label: 'lg_mass_storage'

**Key Parameters**

- Resource **path** (required): Block device or partition path.
- Driver **partition** (optional): Partition suffix when ``path`` names a whole device.
- Driver **mount_label** (default ``lg_mass_storage``): Label passed to ``pmount``.

**Methods**

.. code-block:: python

    storage = target.get_driver("MassStorageDriver")
    target.activate(storage)

    # Mount/unmount
    storage.mount_partition()              # Mount the configured partition
    storage.unmount_partition()            # Unmount partition

    # File operations
    storage.copy_file("/local/BOOT.BIN", "/BOOT/")  # Copy to device
    storage.update_files({
        "/local/BOOT.BIN": "/BOOT.BIN",
        "/local/image.ub": "/image.ub"
    })                                      # Copy multiple files

    target.deactivate(storage)

**Usage Example**

Updating boot files on SD card:

.. code-block:: python

    # Typically used with USBSDMuxDriver to switch SD to host
    storage = target.get_driver("MassStorageDriver")
    target.activate(storage)

    # Mount SD card partition
    storage.mount_partition()

    # Copy boot files
    storage.copy_file("/local/BOOT.BIN", "/BOOT.BIN")
    storage.copy_file("/local/image.ub", "/image.ub")

    # Unmount before switching back to device
    storage.unmount_partition()

    target.deactivate(storage)

**Common Workflow**

Typically used within BootFPGASoC strategy:

.. code-block:: python

    strategy = target.get_driver("BootFPGASoC")

    # Strategy handles SD mux switching
    strategy.transition("sd_mux_to_host")

    # Now storage driver is activated, can mount and copy files
    storage = target.get_driver("MassStorageDriver")
    storage.mount_partition()
    storage.copy_file("/new/BOOT.BIN", "/BOOT.BIN")
    storage.unmount_partition()

    # Switch back and boot
    strategy.transition("sd_mux_to_dut")
    strategy.transition("booted")

**Important Notes**

- Requires USB SD card mux (usually USBSDMuxDriver) to switch card between host and device
- Device path may change based on USB enumeration order
- Consider using udev rules for stable device names
- Partition number depends on SD card layout (typically 1 for first partition)

**Troubleshooting**

- **Device not found**: Verify device path with ``lsblk``, may need to use different /dev entry
- **Permission denied**: Usually requires sudo or running as root
- **Mount fails**: Check if partition is already mounted elsewhere

Kuiper Linux Driver
-------------------

KuiperDLDriver
~~~~~~~~~~~~~~

**Purpose**: Download ADI Kuiper Linux releases and extract boot files from disk images

**Required Resource**: KuiperRelease

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              KuiperRelease:
                cls: KuiperRelease
                release_version: '2023_R2_P1'               # Release version
                cache_path: '/var/cache/kuiper'    # Download cache directory

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  KuiperDLDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  KuiperRelease:
                    release_version: '2023_R2_P1'               # Release version
                    cache_path: '/var/cache/kuiper'    # Download cache directory
                drivers:
                  KuiperDLDriver: {}

**Key Parameters**

- **release** (required): Release version identifier
- **cache_dir** (required): Directory for caching downloaded files

**Supported Releases**

- '2018_R2'
- '2019_R1'
- '2023_R2_P1'

**Methods**

.. code-block:: python

    kuiper = target.get_driver("KuiperDLDriver")
    target.activate(kuiper)

    # Download and extract boot files
    files = kuiper.get_boot_files_from_release()

    # Files returned: list of paths to extracted boot files
    # Typically: ['/path/to/BOOT.BIN', '/path/to/image.ub', ...]

    # Access boot files directly
    boot_bin = kuiper._boot_files.get('BOOT.BIN')

    target.deactivate(kuiper)

**Usage Example**

Downloading Kuiper release:

.. code-block:: python

    kuiper = target.get_driver("KuiperDLDriver")
    target.activate(kuiper)

    print("Downloading Kuiper release...")
    boot_files = kuiper.get_boot_files_from_release()

    print("Boot files available:")
    for file in boot_files:
        print(f"  - {file}")

    # Use with MassStorageDriver to copy files
    storage = target.get_driver("MassStorageDriver")
    target.activate(storage)
    storage.mount_partition()

    for boot_file in boot_files:
        filename = os.path.basename(boot_file)
        storage.copy_file(boot_file, f"/{filename}")

    storage.unmount_partition()
    target.deactivate(storage)
    target.deactivate(kuiper)

**Features**

- Automatic download with progress reporting (via tqdm)
- MD5 checksum verification
- Automatic extraction of .xz and .zip archives
- File extraction from disk image without mounting (via pytsk3)
- Caching to avoid re-downloading
- Supports multiple Kuiper releases

**Implementation Details**

- Extracts files from .img disk images without requiring mount (uses pytsk3 forensic toolkit)
- Caches downloaded releases locally to avoid re-downloading
- Verifies checksums against ADI provided values
- Automatically handles .xz or .zip compression

**Troubleshooting**

- **Download failed**: Check network connectivity and storage space in cache_dir
- **Checksum mismatch**: Download may be corrupted, try clearing cache and re-downloading
- **Extraction fails**: Ensure pytsk3 is installed with filesystem support

**Notes**

- First run downloads the full release (can be large, 100+MB)
- Subsequent runs use cached version (fast)
- Boot files extracted to cache_dir automatically
- Used by BootFPGASoC strategy for automatic Kuiper boot

Cloudsmith Download Driver
--------------------------

CloudsmithDLDriver
~~~~~~~~~~~~~~~~~~

**Purpose**: Resolve and download boot artifacts (e.g. ``BOOT.BIN``) from
a Cloudsmith package repository, mirroring KuiperDLDriver but for
individual files served over a CDN.

**Required Resource**: CloudsmithRelease

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              CloudsmithRelease:
                cls: CloudsmithRelease
                fpga_carrier: 'zcu102'
                daughter_card: 'adrv9009'
                ## version: '...'   # optional pin; omit for latest

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  CloudsmithDLDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  CloudsmithRelease:
                    fpga_carrier: 'zcu102'
                    daughter_card: 'adrv9009'
                    # version: '...'   # optional pin; omit for latest
                drivers:
                  CloudsmithDLDriver: {}

Set ``CLOUDSMITH_API_TOKEN`` in the environment (or ``api_token`` on the
resource) before activating the driver.

**Methods**

.. code-block:: python

    cloudsmith = target.get_driver("CloudsmithDLDriver")
    target.activate(cloudsmith)

    # Resolve (latest or pinned), download, verify sha256, cache.
    path = cloudsmith.get_boot_file_path()

    # Strategy-facing contract (same shape as KuiperDLDriver):
    boot_files = cloudsmith.get_boot_files_from_release()  # -> [path]

    target.deactivate(cloudsmith)

**Features**

- Resolves the latest matching package by ``(carrier, daughter-card,
  filename)``, or an exact ``version`` pin for reproducibility
- Streaming download with retry/backoff and tqdm progress
- SHA256 verification against the checksum reported by the Cloudsmith API
- Caches resolved artifacts in ``cache_path`` (``cache_info.json``)
- Drop-in for the ``kuiper`` binding on BootFPGASoC / BootFPGASoCSSH /
  BootFPGASoCTFTP — exposes ``get_boot_files_from_release()`` /
  ``_boot_files``

**Notes**

- Unlike Kuiper, no disk-image mount is involved (the artifact is an
  individual file), so ``pytsk3`` is not required.
- See :doc:`resources` → CloudsmithRelease for the full parameter set.

FPGA JTAG Driver
----------------

.. _xilinxjtagdriver:

XilinxJTAGDriver
~~~~~~~~~~~~~~~~

**Purpose**: Drive a Xilinx JTAG cable via ``xsdb`` to program FPGAs
(Virtex/Artix/Kintex), load a Microblaze kernel, or download and start an
arbitrary bare-metal ELF on a Zynq-7000 Cortex-A9 core. Supports both local
execution and remote execution (when the test runner has to ``ssh`` into an
exporter host that owns the JTAG cable).

Used by the ``BootFabric`` strategy (Microblaze no-Linux flow) and the
``BootNoOSJTAG`` strategy (no-OS bare-metal ELF flow — see :doc:`strategies`).
Also used by ``BootZynq7000JTAGRecovery`` for the JTAG U-Boot bootstrap step.

Requires Vivado/Vitis (``xsdb``) to be installed on the host that owns the JTAG
cable; see :doc:`hardware-ci-runner-setup` for host setup.

**Required Resources**

- ``XilinxDeviceJTAG``: JTAG target IDs and on-host firmware paths.
- ``XilinxVivadoTool``: Path to the ``xsdb`` binary (and optionally the
  Vivado root from which it is derived).

**Bindings**: ``xilinxdevicejtag``, ``xilinxvivado``

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            vcu118_group:
              XilinxVivadoTool:
                cls: XilinxVivadoTool
                vivado_path: '/tools/Xilinx/2025.1/Vivado'
                ## xsdb_path is auto-derived from vivado_path if omitted.

              XilinxDeviceJTAG:
                cls: XilinxDeviceJTAG
                root_target: 1                        # FPGA fabric target ID
                microblaze_target: 3                  # Microblaze processor target ID
                bitstream_path: '/builds/system_top.bit'
                kernel_path:    '/builds/simpleImage.vcu118.strip'

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              vcu118:
                resources:
                  RemotePlace:
                    name: vcu118_place
                drivers:
                  XilinxJTAGDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              vcu118:
                resources:
                  XilinxVivadoTool:
                    vivado_path: '/tools/Xilinx/2025.1/Vivado'
                    # xsdb_path is auto-derived from vivado_path if omitted.

                  XilinxDeviceJTAG:
                    root_target: 1                        # FPGA fabric target ID
                    microblaze_target: 3                  # Microblaze processor target ID
                    bitstream_path: '/builds/system_top.bit'
                    kernel_path:    '/builds/simpleImage.vcu118.strip'

                drivers:
                  XilinxJTAGDriver: {}

**Key Parameters** (on ``XilinxDeviceJTAG`` / ``XilinxVivadoTool``)

- **root_target** (default=1): JTAG target ID for the FPGA fabric (as reported by ``xsdb`` ``targets`` command)
- **microblaze_target** (default=3): JTAG target ID for the Microblaze processor core
- **bitstream_path** (optional): Path to ``.bit`` bitstream (required for ``flash_bitstream``)
- **kernel_path** (optional): Path to Microblaze Linux kernel image (``.strip``), required for ``download_kernel``
- **serial** (optional): JTAG cable serial; restricts every target the driver selects to that
  cable (see :ref:`cable selection <xilinx-jtag-cable-agent>`)
- **agent_url** (optional): ``tcp:<host>:<port>`` of a hw_server for xsdb to connect to from
  the client (see :ref:`cable selection <xilinx-jtag-cable-agent>`)
- **vivado_path** (optional, default ``/tools/Xilinx/2025.1/Vivado``): Root of the Vivado install
- **xsdb_path** (optional): Absolute path to ``xsdb``. If unset, derived as
  ``{dirname(vivado_path)}/Vitis/bin/xsdb`` (the standard 2022.2+ layout).

**Methods**

*Microblaze / fabric methods* (used by ``BootFabric``):

.. code-block:: python

    jtag = target.get_driver("XilinxJTAGDriver")
    target.activate(jtag)

    jtag.connect_jtag()                        # xsdb 'connect'
    jtag.flash_bitstream()                     # fpga -f <bitstream_path> at root_target
    jtag.download_kernel()                     # dow <kernel_path> at microblaze_target
    jtag.start_execution()                     # 'con' on microblaze_target
    jtag.load_bitstream_and_kernel_and_start() # all three in one xsdb session
    jtag.disconnect_jtag()                     # xsdb 'disconnect'

*Zynq-7000 bare-metal / ELF method* (used by ``BootNoOSJTAG``):

.. py:method:: load_and_run_elf(elf_path, a9_target_name='*Cortex-A9 MPCore #0', bitstream_path=None, ps7_init_tcl=None)

   JTAG-load and start an arbitrary bare-metal ELF on a Zynq-7000 A9 core.

   Runs the following ``xsdb`` sequence in a single session:

   .. code-block:: none

      connect
      targets -set -filter {name =~ "<a9_target_name>"}
      rst -system
      # if bitstream_path:
      fpga -f <bitstream_path>
      # if ps7_init_tcl:
      source <ps7_init_tcl>
      ps7_init
      ps7_post_config
      dow <elf_path>
      con

   All three path arguments are resolved to absolute paths before being
   embedded in the TCL script, because ``xsdb`` runs the script from its
   own working directory (not the caller's), so a relative ``dow`` or
   ``fpga -f`` path would fail to open the file.

   :param elf_path: Host path to the ELF to download (required).
   :param a9_target_name: ``xsdb`` target filter pattern (default ``'*Cortex-A9 MPCore #0'``).
     Name-pattern matching is used rather than a fixed integer index because
     Zynq-7000 target ordering shifts when the PL is loaded.
   :param bitstream_path: Host path to ``.bit`` bitstream; programs the PL
     before downloading the ELF. ``None`` skips this step.
   :param ps7_init_tcl: Host path to ``ps7_init.tcl``; runs ``ps7_init`` +
     ``ps7_post_config``. ``None`` skips PS initialisation.
   :raises ExecutionError: if ``xsdb`` returns a non-zero exit code.

*Zynq-7000 U-Boot bootstrap method* (used by ``BootZynq7000JTAGRecovery``):

.. py:method:: load_zynq_uboot(ps7_init_tcl, uboot_elf, a9_target_name='*Cortex-A9 MPCore #0', bitstream_path=None, fsbl_elf=None)

   JTAG-bootstrap U-Boot on a Zynq-7000 device. Issues ``rst -system``
   first to clear residual DDR/PS state, then sources ``ps7_init.tcl``,
   optionally loads the PL bitstream, optionally downloads + runs an FSBL,
   downloads ``uboot_elf``, and starts execution with ``con``.

   :param ps7_init_tcl: Required. Host path to ``ps7_init.tcl``.
   :param uboot_elf: Required. Host path to ``u-boot.elf``.
   :param a9_target_name: ``xsdb`` target filter (default ``'*Cortex-A9 MPCore #0'``).
   :param bitstream_path: Optional PL bitstream to flash before U-Boot.
   :param fsbl_elf: Optional FSBL; downloaded and run briefly before U-Boot.

*CPU halt*:

.. code-block:: python

    jtag.stop_zynq_cpu(a9_target_name='*Cortex-A9 MPCore #0')
    # halts A9 #0 — used between failed bootstrap attempts

.. _zynqmp-boot-mode-override:

*ZynqMP (UltraScale+) boot mode override*:

A ZynqMP reads its boot mode from the mode switches at power-on, but software can
override it. ``CRL_APB.BOOT_MODE_USER`` (``0xFF5E0200``, UG1087) holds an alternate
mode in bits [15:12] and a ``use_alt`` flag in bit 8. The BootROM uses that mode on
the next **system reset**. These methods write the register over JTAG, so a board
can boot from a different device without anyone changing its switches:

.. code-block:: python

    jtag = target.get_driver("XilinxJTAGDriver")
    target.activate(jtag)

    jtag.get_zynqmp_boot_mode()
    # {'pins_name': 'jtag', 'use_alt': False, 'effective_name': 'jtag', ...}

    jtag.set_zynqmp_boot_mode("sd1-ls")   # write 0xE100, then rst -system:
                                          # the board boots its SD card
    jtag.set_zynqmp_boot_mode("jtag")     # stop an SD-strapped board at the BootROM
    jtag.set_zynqmp_boot_mode("qspi32", reset=False)  # applies at the next reset
    jtag.clear_zynqmp_boot_mode_override()            # the switches apply again

- **Modes** (UG1085 boot mode table): ``jtag`` (0x0), ``qspi24`` (0x1), ``qspi32``
  (0x2), ``sd0`` (0x3), ``nand`` (0x4), ``sd1`` (0x5), ``emmc`` (0x6), ``usb0``
  (0x7), ``pjtag0`` (0x8), ``pjtag1`` (0x9) and ``sd1-ls`` (0xE, SD1 with a level
  shifter). An integer from 0x0 to 0xF also works.
- **What it returns.** Each method returns the decoded registers:

  - ``pins`` / ``pins_name``: the switches, read from ``BOOT_MODE_POR``
    (``0xFF5E0204``) bits [3:0]. That register holds three copies of the
    pins: a ZCU102 with its switches on SD1-LS reads ``0x0EEE``.
  - ``use_alt`` and ``alt_boot_mode``: the override.
  - ``effective`` / ``effective_name``: the mode the next system reset boots.

  ``BOOT_MODE_USER[3:0]`` reports the overridden mode once ``use_alt`` is set,
  not the switches. On a board strapped for JTAG, writing ``0xE100`` reads back
  as ``0x0000E10E``.
- **How long it lasts.** The override survives system resets and is cleared by
  a power-on reset, so a power cycle hands the board back to its switches.
- **Multiboot.** By default ``set_zynqmp_boot_mode`` clears ``CSU_MULTI_BOOT``
  (``0xFFCA0010``) first, so the BootROM searches from ``BOOT.BIN``.
- **Readback check.** Each method raises ``ExecutionError`` if the register
  doesn't read back as written.
- **Verified 2026-11-07** on the ADRV9009-ZU11EG / ADRV2CRR-FMC (place ``tron``,
  switches on JTAG):

  - ``set_zynqmp_boot_mode("sd1-ls")`` booted the SD card through FSBL, U-Boot
    and Linux to a login prompt.
  - The override was still set after that reset.
  - A power cycle cleared it.

- **Verified 2026-11-07** on a ZCU102 (place ``mini2``, switches on SD1-LS). The BootROM's
  error register ``PMU_GLOBAL.CSU_BR_ERROR`` (``0xFFD80528``) shows whether it tried to
  boot. The SD card was unreachable during this test, so every SD attempt failed and logged
  error 0x3B:

  - ``set_zynqmp_boot_mode("jtag")`` read back ``0x100``. After the reset the error
    register was unchanged and the A53 cores stayed in reset, so the BootROM made no boot
    attempt.
  - ``set_zynqmp_boot_mode("sd1-ls")`` from there logged a second 0x3B error, so the
    BootROM tried SD again.
  - With the SD card reachable again, a board held in JTAG mode sent no serial output for
    45 s. ``set_zynqmp_boot_mode("sd1-ls")``, with no power cycle, then booted it through
    FSBL, BL31, U-Boot and Linux to a login prompt in 43 s.

**Remote vs Local Execution**

The driver runs ``xsdb`` locally unless *any* sibling resource on the target
exposes a ``host`` attribute (i.e. came from a ``NetworkResource``). In that
case, the TCL script is pushed to the exporter via ``scp`` and ``xsdb`` is
invoked via ``ssh <host> xsdb <remote_script>``. The temporary script file is
removed from the exporter after each call. This matches the
coordinator/exporter topology where the JTAG cable lives on the exporter host.

.. _xilinx-jtag-cable-agent:

**Cable selection, remote hw_server and xsdb lookup**

Every xsdb script the driver runs passes through one rewrite step first, so these settings
apply to all of its methods, including ``run()``:

- **serial** (on ``XilinxDeviceJTAG``):

  - ``targets -set [-nocase] -filter {expr}`` becomes
    ``-filter {(expr) && jtag_cable_serial == "<serial>"}``.
  - ``targets <n>`` (``root_target``, ``microblaze_target``) selects the n-th target *on that
    cable*. With only one cable on the host that's the same target as before.
  - A wrong serial matches no target, so the call fails instead of driving another board.
  - A target selection in any other form raises ``ExecutionError``.
- **agent_url** (on ``XilinxDeviceJTAG``):

  - xsdb runs on the client, and every ``connect`` (or ``connect -url`` to the local
    hw_server) becomes ``connect -url <agent_url>``. Payloads stay on the client.
  - ``tcp::3121`` (empty host) means the place's exporter host. The exporter's hw_server has to
    listen on the network, which is its default (``TCP::3121``).
  - A ``jtag_url`` naming any other hw_server is left as it is.
- **xsdb lookup**: ``XilinxVivadoTool`` is optional. Without it the driver uses the ``xsdb``
  entry of the environment's ``tools:`` section, else ``xsdb`` on ``PATH``.

.. code-block:: yaml

    imports:
      - adi_lg_plugins
    tools:
      xsdb: /tools/Xilinx/2025.1/Vitis/bin/xsdb
    targets:
      main:
        resources:
          XilinxDeviceJTAG:
            agent_url: tcp:tron.local:3121   # tron's hw_server, xsdb runs here
            serial: '210299A567FE'           # the cable on that hw_server
        drivers:
          XilinxJTAGDriver: {}

An exporter can only publish ``serial`` or ``agent_url`` once its own labgrid-plugins install has
these attributes, so update the exporter before adding them to its configuration.

*Generic commands*:

.. code-block:: python

    out = jtag.run(['targets -set -nocase -filter {name =~ "PSU"}',
                    'puts [mrd -force -value 0xff5e0200]'])   # one session, returns stdout
    jtag.program_bitstream("system_top.bit")   # fpga -f at root_target (default: bitstream_path)
    jtag.load("system_top.bit")                # BootstrapProtocol: .bit/.bin -> program_bitstream,
                                               # .elf -> load_and_run_elf on Cortex-A9 #0
    jtag.force_bootmode_reset("sd")            # = set_zynqmp_boot_mode("sd1-ls", reset=True)

- **run()** wraps the commands in ``connect`` … ``disconnect`` (``interactive=True`` leaves
  the session open until xsdb exits). It raises ``ExecutionError`` if xsdb fails.
- **force_bootmode_reset()** takes the boot mode names of the MLE labgrid fork and upstream
  labgrid PR #706, in addition to everything :ref:`set_zynqmp_boot_mode
  <zynqmp-boot-mode-override>` takes:

  - ``ps_jtag`` / ``jtag`` → ``jtag``
  - ``quad_spi_24`` → ``qspi24``
  - ``quad_spi_32`` / ``qspi`` → ``qspi32``
  - ``sd_0`` → ``sd0``, ``sd_1`` → ``sd1``
  - ``sd`` / ``sd_1_ls`` → ``sd1-ls``
  - ``usb`` / ``usb_0`` → ``usb0``
  - ``pjtag_0`` / ``pjtag_1``

  A full register word with ``use_alt`` set (``"0xE100"``) also works. A word without
  ``use_alt`` is rejected, because the BootROM would ignore it.

Checked 2026-11-07:

- **serial**: on mini2's ZCU102 and nemo's ZC706 through the coordinator, ``get``/``set`` boot
  mode, ``run()``, ``program_bitstream`` and ``load(".bit")`` worked with the right serial and
  failed with a wrong one.
- **agent_url**: xsdb on nemo, with no ``XilinxVivadoTool`` bound, drove tron's hw_server
  (``tcp:10.0.0.79:3121``), and ``force_bootmode_reset("sd")`` set tron to SD1-LS.

**Troubleshooting**

- **``xsdb: command not found``**: ``xsdb_path`` is wrong. Override it explicitly on ``XilinxVivadoTool``.
- **Bitstream flash fails**: Run ``xsdb -interactive`` on the host owning the JTAG cable and issue ``targets`` — confirm ``root_target`` matches.
- **Remote ssh prompts for password**: Set up passwordless SSH keys to the exporter host; the driver never sends a password.
- **``load_and_run_elf`` fails with "can't open file"**: Ensure all paths passed to ``load_and_run_elf`` are absolute (the method does this automatically) or exist on the host running ``xsdb``; if using remote execution the paths must exist on the exporter host, not the test-runner host.

OpenFPGALoaderDriver
~~~~~~~~~~~~~~~~~~~~

**Purpose**: Program FPGA fabric with `openFPGALoader <https://github.com/trabucayre/openFPGALoader>`_
through one exactly selected USB JTAG probe - no Vivado install required. Used by the
``BootOpenFPGALoader`` strategy.

labgrid 26.1 added its own ``OpenFPGALoaderDriver`` (for ``AlteraUSBBlaster`` / ``USBDebugger``,
with ``image``, ``board`` and ``frequency``). Importing ``adi_lg_plugins`` replaces it with
this driver under the same name, so existing env files keep working; labgrid's own driver is not
available while this package is imported.

**Required Resource**: ``USBDebugger``, ``NetworkUSBDebugger``, or ``XilinxDeviceJTAG`` (the
``interface`` binding), identifying the exporter that owns the probe.

**Configuration** (driver arguments)

.. code-block:: yaml

    drivers:
      OpenFPGALoaderDriver:
        cable: ft2232                 # or board: arty (mutually exclusive)
        fpga_part: xc7z035ffg676
        usb_busnum: 1                 # with usb_devnum, or usb_serial
        usb_devnum: 5
        allow_flash: false
        timeout: 300

**Key Parameters**

- **board** / **cable**: A named openFPGALoader board, or an explicit cable type when no board
  profile exists (one or the other)
- **fpga_part** (optional): Exact FPGA part and package
- **usb_busnum** + **usb_devnum**, or **usb_serial**: Select exactly one probe, so a host
  with several identical cables programs the right board
- **frequency** (optional): JTAG clock in Hz
- **allow_flash** (default=False): ``load()`` always writes volatile SRAM. Writing flash needs
  both ``allow_flash: true`` here and an explicit ``program(path, write_flash=True)`` call.
- **timeout** (default=300): Seconds allowed for one openFPGALoader run

openFPGALoader runs on the exporter, next to the probe. A caller-local bitstream is staged
there first. A file that is already on the exporter can be given as ``exporter:/path``. An
absolute path that doesn't exist locally on a remote place is also taken as an exporter path,
which is what the ``bitstream-path`` place tags hold. Either way the file is checked to exist on
the exporter before openFPGALoader runs. See :doc:`../yaml-reference/drivers` for complete
Exporter and Local examples.

.. _openfpgaloader-lab-boards:

**Lab boards** (checked 2026-11-07). Each place carries ``openfpgaloader-board`` or
``openfpgaloader-cable`` plus ``openfpgaloader-usb-serial`` tags. On every board below, an
SRAM load of a stock bitstream went through this driver via the coordinator, and was confirmed
with ``--detect`` before and after:

.. list-table::
   :header-rows: 1
   :widths: 12 26 14 22 26

   * - Place
     - Board
     - FPGA
     - Selection
     - SRAM load
   * - ``bq``
     - ZC706 + ADRV9371
     - XC7Z045
     - ``board: zc706``
     - 7.6 MB ``.bit``, 11 s
   * - ``nemo``
     - ZC706 + ADRV9009
     - XC7Z045
     - ``board: zc706``
     - 7.6 MB ``.bit``, 11 s
   * - ``lablp``
     - ADRV9361-Z7035 / ADRV1CRR-FMC
     - XC7Z035
     - ``cable: digilent_hs2``
     - 4.2 MB ``.bit``, 6 s
   * - ``mini2``
     - ZCU102 + AD9081
     - XCZU9EG
     - ``board: zcu102``
     - 13.4 MB raw ``.bin``, 20 s
   * - ``tron``
     - ADRV9009-ZU11EG / ADRV2CRR-FMC
     - XCZU11EG
     - ``cable: digilent_hs2``
     - 14.5 MB ``.bit``, 21 s
   * - ``nuc``
     - VCU118 + FMCDAQ3
     - XCVU9P
     - ``board: vcu118``
     - 29.9 MB ``.bit``, 44 s

Notes for these boards:

- **openFPGALoader build.** Every exporter runs ``/usr/local/bin/openFPGALoader``, a symlink to
  ``/opt/openFPGALoader/v1.2.0-39bb588-xc7z035/``. That is upstream commit ``39bb588`` with
  one added device-table entry for the XC7Z035 (IDCODE ``0x23732093``), which upstream still
  lacks. The build needs the ``libhidapi-libusb0`` runtime package.
- **Probes need board power.** The boards' on-board Digilent probes appear on USB only while
  the board is powered. ``BootOpenFPGALoader`` therefore waits ``power_settle_time`` after
  power-on; rendered environments default it to 10 s (``openfpgaloader-power-settle`` tag).
- **ZynqMP.** Before the load the PL is listed as ``zynqmp_cfgn`` (unconfigured), and after it
  as ``zynqmp``. A ZynqMP ``BOOT.BIN`` stores the PL bitstream as byte-swapped 32-bit words.
  Swap them back (sync word ``AA995566``) to get a raw ``.bin`` that openFPGALoader accepts.
- **hw_server.** openFPGALoader can open the probe while ``hw_server`` is running, as long as
  no ``xsdb`` session is connected at that moment.
- **Rendering an env.** To get a programming env for a place whose ``boot-strategy`` is
  something else, run
  ``adi-lg-hw-ci render-env --place <name> --strategy BootOpenFPGALoader --out env.yaml``.

Tick Runtime Drivers
--------------------

``TickFpgaManagerDriver`` (program the FPGA through the ``fpga_manager`` sysfs),
``TickOverlayDriver`` (apply/remove a device-tree overlay through configfs), and
``TickModuleDriver`` (``insmod`` the kernel module and optionally restart ``iiod``) deploy the
Tick ``axi_timed_command_scheduler`` IP onto a board that has already booted Linux. They read
their artifact paths from a ``TickArtifacts`` resource and are orchestrated by the
``BootTickFPGASSH`` strategy. See :doc:`tick` for a complete environment.

Software Provisioning Driver
----------------------------

SoftwareInstallerDriver
~~~~~~~~~~~~~~~~~~~~~~~

**Purpose**: Install packages, clone git repositories, copy local directories, and run build/test commands on a DUT. Used by ``SoftwareProvisioningStrategy``.

**Bindings**: ``command`` (``CommandProtocol``), ``file_transfer`` (``FileTransferProtocol``). Typically bound to ``ADIShellDriver`` or ``SSHDriver``.

**Configuration**

.. tab-set::

    .. tab-item:: Exporter

        ``resources.yaml`` (on exporter host):

        .. code-block:: yaml

            my_group:
              NetworkService:
                cls: NetworkService
                address: '10.0.0.23'
                username: 'root'
                password: 'analog'

        ``target.yaml`` (on client):

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  RemotePlace:
                    name: my_place
                drivers:
                  SSHDriver: {}
                  SoftwareInstallerDriver: {}

    .. tab-item:: Local (Non-Exporter)

        .. code-block:: yaml

            imports:
              - adi_lg_plugins
            targets:
              main:
                resources:
                  NetworkService:
                    address: '10.0.0.23'
                    username: 'root'
                    password: 'analog'
                drivers:
                  SSHDriver: {}
                  SoftwareInstallerDriver: {}

**Key Parameters**

None — the driver auto-detects the package manager on the target (``apt-get``, ``dnf``, ``opkg``, ``pacman``, or ``apk``).

**Methods**

.. code-block:: python

    installer = target.get_driver("SoftwareInstallerDriver")
    target.activate(installer)

    installer.install_package("git", update=True)
    installer.clone_repo(
        "https://github.com/analogdevicesinc/libiio",
        "/opt/libiio",
        branch="main",
    )
    installer.copy_directory("/host/patches", "/opt/patches")   # tar → scp → untar
    installer.run_build("make -j4", directory="/opt/libiio")
    installer.run_binary("/opt/libiio/iio_info", args="-s")
    installer.run_test("pytest tests/", directory="/opt/libiio")

**Notes**

- ``copy_directory`` tars the local tree, transfers the archive via the bound ``FileTransferProtocol``, and untars on the target. Requires ``tar`` on both sides.
- ``run_build`` uses a 1-hour timeout to accommodate large builds.
- If ``git`` is missing, ``clone_repo`` calls ``install_package("git")`` first.

**Troubleshooting**

- **"No supported package manager found"**: The target's PATH lacks ``apt-get``/``dnf``/``opkg``/``pacman``/``apk``. Install one or extend the driver.
- **Build timeout**: A 3600 s ceiling is baked in. For longer builds, split the work into smaller build steps.

See Also
--------

- :doc:`../api/drivers` - Complete driver API reference
- :doc:`resources` - Resource configuration guide
- :doc:`strategies` - Strategy usage guide
- :doc:`../getting-started/quickstart` - Quick start examples
