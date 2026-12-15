#!/usr/bin/env bash
# Bootstrap a Linux systemd exporter. Prompts use the terminal even under curl | bash.
set -Eeuo pipefail

die() {
    printf 'Error: %s\n' "$*" >&2
    if [[ -n ${stage:-} ]]; then
        report failed "Exporter setup failed during: $stage"
    fi
    exit 1
}

prompt() {
    local label=$1 default=${2-} answer
    printf '%s' "$label" >&3
    [[ -z $default ]] || printf ' [%s]' "$default" >&3
    printf ': ' >&3
    IFS= read -r -u 3 answer || die "Setup cancelled."
    printf '%s' "${answer:-$default}"
}

report() {
    [[ -n ${deployment_token:-} ]] || return 0
    if ! LABGRID_INSTALL_TOKEN="$deployment_token" python3 - "$dashboard" "$exporter" "$attempt" "$@" <<'PY'
import json
import os
import sys
import urllib.request

base, hostname, attempt, status, message = sys.argv[1:]

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

request = urllib.request.Request(
    f"{base}/api/deployments/events",
    data=json.dumps(dict(
        event_id=f"exporter-{attempt}-{status}", hostname=hostname, status=status, message=message,
    )).encode(),
    headers={"Content-Type": "application/json",
             "Authorization": "Bearer " + os.environ["LABGRID_INSTALL_TOKEN"]},
)
try:
    with urllib.request.build_opener(NoRedirect).open(request, timeout=8):
        pass
except (OSError, ValueError) as exc:
    print(f"Deployment report failed: {exc}", file=sys.stderr)
    sys.exit(1)
PY
    then
        printf 'Dashboard reporting is unavailable; continuing locally.\n' >&2
        deployment_token=
    fi
}

ser2net_supported() {
    local version
    version=$("$1" -v 2>&1) || return 1
    [[ $version =~ ([0-9]+)\.([0-9]+)\.([0-9]+) ]] || return 1
    (( BASH_REMATCH[1] > 4 ||
        (BASH_REMATCH[1] == 4 && (BASH_REMATCH[2] > 6 ||
        (BASH_REMATCH[2] == 6 && BASH_REMATCH[3] >= 1))) ))
}

write_serial_config() {
    # YAML accepts JSON string scalars. Reject Jinja syntax in paths before rendering.
    python3 - "$@" <<'PY'
import json
import sys
from pathlib import Path

path, group, serial, speed = sys.argv[1:]
Path(path).write_text(
    f"{group}:\n  console:\n    cls: RawSerialPort\n"
    f"    port: {json.dumps(serial)}\n    speed: {int(speed)}\n",
    encoding="utf-8",
)
PY
}

write_unit() {
    cat <<UNIT
[Unit]
Description=Labgrid exporter ($exporter)
Wants=network-online.target
After=network-online.target

[Service]
User=$service_user
WorkingDirectory=$config_dir
Environment="PATH=$exporter_path"
EnvironmentFile=-/etc/labgrid/$exporter.env
ExecStart=$install_dir/venv/bin/labgrid-exporter -c $coordinator -n $exporter --hostname=$advertise $config
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
UNIT
}

exporter_visible() {
    timeout 6 "$install_dir/venv/bin/labgrid-client" -x "$coordinator" resources 2>/dev/null |
        awk -v prefix="$exporter/" 'index($1, prefix) == 1 {found=1} END {exit !found}'
}

main() {
    dashboard=${1-}
    dashboard=${dashboard%/}
    [[ $dashboard =~ ^https?://([a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(:[0-9]+)?$ ]] ||
        die "Pass the dashboard origin as the first argument, such as https://lab.example.org."
    local dashboard_host=${BASH_REMATCH[1]}
    [[ $(uname -s) == Linux && -d /run/systemd/system ]] ||
        die "Run this on the Linux exporter host with systemd."
    (( EUID != 0 )) || die "Run as your normal user with sudo access."
    local tool
    for tool in curl sudo systemctl timeout; do
        command -v "$tool" >/dev/null || die "$tool is required."
    done
    exec 3<>/dev/tty || die "Run this in an interactive terminal."
    service_user=$(id -un)
    [[ $service_user =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ && $HOME =~ ^/[a-zA-Z0-9_./-]+$ ]] ||
        die "The service needs a standard Linux username and home directory path."

    coordinator=$(prompt "Coordinator gRPC host:port" "$dashboard_host:20408")
    [[ $coordinator =~ ^([a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\]):[0-9]{1,5}$ ]] ||
        die "Enter a hostname or IP and gRPC port."
    local port=${coordinator##*:}
    (( 10#$port >= 1 && 10#$port <= 65535 )) || die "The gRPC port must be 1–65535."
    exporter=$(prompt "Unique exporter name" "$(hostname -s | tr '[:upper:]' '[:lower:]')")
    [[ $exporter =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]] ||
        die "Use a lowercase hostname-style exporter name."
    advertise=$(prompt "Exporter hostname or IP reachable from clients" "$(hostname -f 2>/dev/null || hostname)")
    [[ $advertise =~ ^([a-zA-Z0-9.-]+|[0-9a-fA-F:]+)$ ]] ||
        die "Enter a hostname or IP for client connections."

    install_dir="$HOME/.local/share/labgrid-exporter/$exporter"
    local unit="labgrid-exporter-$exporter.service"
    [[ ! -e $install_dir && ! -L $install_dir ]] ||
        die "$install_dir already exists. Pick a different exporter name or inspect the existing installation."
    if systemctl cat "$unit" >/dev/null 2>&1; then
        die "$unit already exists. Pick a different exporter name."
    fi

    local source_config serial group speed needs_serial=y
    source_config=$(prompt "Absolute path to an existing exporter YAML, or Enter to configure a serial DUT")
    if [[ -n $source_config ]]; then
        [[ $source_config =~ ^/[a-zA-Z0-9_./-]+$ && -r $source_config && -f $source_config ]] ||
            die "Enter a readable absolute YAML path without spaces."
        config=$source_config
        needs_serial=$(prompt "Does the config use serial consoles? (Y/n)" "y")
    else
        printf 'Serial adapters on this host:\n' >&3
        ls -1 /dev/serial/by-id/ >&3 2>/dev/null || true
        serial=$(prompt "Serial device path, such as /dev/serial/by-id/usb-…")
        [[ $serial =~ ^/dev/[a-zA-Z0-9_./:+-]+$ && -c $serial ]] ||
            die "Connect the serial adapter and enter its /dev path."
        [[ -r $serial && -w $serial ]] ||
            die "$service_user needs read and write access to $serial. Set the device group permissions and sign in again."
        group=$(prompt "Resource group for the DUT" "dut")
        [[ $group =~ ^[a-zA-Z0-9_-]+$ ]] || die "Use letters, numbers, underscores, or hyphens."
        speed=$(prompt "DUT baud rate" "115200")
        [[ $speed =~ ^[1-9][0-9]{0,7}$ ]] || die "Enter a positive baud rate."
        config="$install_dir/resources.yaml"
    fi
    config_dir=${config%/*}
    : "${config_dir:=/}"

    deployment_token=
    if [[ $dashboard == https://* ]] ||
        [[ $(prompt "Dashboard uses HTTP. Send a deployment token over this connection? (y/N)" "n") == y ]]; then
        printf 'Deployment token (optional, from the coordinator admin): ' >&3
        IFS= read -r -s -u 3 deployment_token || die "Setup cancelled."
        printf '\n' >&3
    fi
    [[ $(prompt "Install and start $unit for $coordinator? (y/N)" "n") == y ]] ||
        die "Installation cancelled."
    sudo -v
    command -v python3 >/dev/null || die "Install Python 3.10+ and its venv module first."
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
        die "Python 3.10 or newer is required."
    attempt="$(date +%s)-$$"
    local stage="prepare installation"
    trap 'report failed "Exporter setup failed during: $stage"' ERR
    trap 'report failed "Exporter setup was interrupted"; exit 130' INT TERM
    report installer_started "Installing Labgrid exporter $exporter"

    stage="install package dependencies"
    local serial_program=""
    if command -v apt-get >/dev/null; then
        sudo apt-get update
        sudo apt-get install -y --no-install-recommends python3-venv git libiio0
    fi
    if [[ $needs_serial != n ]]; then
        serial_program=$(command -v ser2net || true)
        if [[ -z $serial_program ]] || ! ser2net_supported "$serial_program"; then
            command -v apt-get >/dev/null ||
                die "Install ser2net 4.6.1 or newer and run setup again."
            sudo apt-get install -y --no-install-recommends build-essential pkg-config libyaml-dev libssl-dev
            stage="build ser2net"
            local ser2net_script
            mkdir -p -- "$HOME/.local/share"
            ser2net_script=$(mktemp)
            curl --fail --silent --show-error --location "$dashboard/api/deployments/install-ser2net.sh" -o "$ser2net_script"
            LABGRID_KEEP_SYSTEM_SER2NET=1 bash "$ser2net_script" "$HOME/.local/share/labgrid-ser2net"
            rm -f -- "$ser2net_script"
            serial_program="$HOME/.local/share/labgrid-ser2net/sbin/ser2net"
            ser2net_supported "$serial_program"
        fi
    fi
    exporter_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/bin"
    if [[ -n $serial_program ]]; then
        [[ $serial_program =~ ^/[a-zA-Z0-9_./-]+$ ]] || die "Unsupported ser2net executable path."
        exporter_path="${serial_program%/*}:$exporter_path"
    fi

    stage="install Labgrid"
    mkdir -p -- "${install_dir%/*}"
    (umask 077; mkdir -- "$install_dir")
    python3 -m venv "$install_dir/venv"
    # Use a tested immutable checkout. The project is not published on PyPI.
    "$install_dir/venv/bin/python" -m pip install 'labgrid==26.0.1' \
        'labgrid-plugins @ git+https://github.com/tfcollins/labgrid-plugins.git@d403f9866e570d1cf37b09040f896ddd06ea07ac'
    local site_packages
    site_packages=$("$install_dir/venv/bin/python" -c 'import site; print(site.getsitepackages()[0])')
    printf 'import adi_lg_plugins\n' > "$site_packages/adi_lg_plugins_register.pth"
    "$install_dir/venv/bin/python" -c 'import adi_lg_plugins'
    report packages_installed "Labgrid and exporter dependencies installed"

    stage="check coordinator and exporter name"
    local existing
    existing=$(timeout 15 "$install_dir/venv/bin/labgrid-client" -x "$coordinator" -vv resources --exporter "$exporter")
    if [[ -n $existing ]]; then
        die "Exporter $exporter already has resources on the coordinator. Choose another name."
    fi

    stage="install the systemd service"
    [[ -n $source_config ]] || write_serial_config "$config" "$group" "$serial" "$speed"
    report setup_started "Installing $unit"
    # noclobber makes concurrent installs of the same service fail safely.
    write_unit | sudo bash -o noclobber -c 'cat > "/etc/systemd/system/$1"' bash "$unit"
    sudo systemctl daemon-reload
    sudo systemctl enable --now "$unit"

    stage="verify resource registration"
    local ready=0 try
    for ((try=0; try<8; try++)); do
        if systemctl is-active --quiet "$unit" && exporter_visible; then
            ready=1
            break
        fi
        sleep 2
    done
    if (( ! ready )); then
        die "Check sudo journalctl -u $unit and the coordinator address. The service is installed."
    fi
    report exporter_ready "$unit is active and resources are visible"
    trap - ERR INT TERM
    printf '\nExporter %s is running. Service: %s\n' "$exporter" "$unit"
    if [[ -z $source_config ]]; then
        printf 'In the dashboard, create a place with match %s/%s/*, then acquire it and check the console.\n' "$exporter" "$group"
    else
        printf 'In the dashboard, open Resources to find this exporter and create a place for each DUT.\n'
    fi
}

# Keep this invocation last so a truncated download cannot start installation.
if [[ ${BASH_SOURCE[0]:-} == "$0" || -z ${BASH_SOURCE[0]:-} ]]; then main "$@"; fi
