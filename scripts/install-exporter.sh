#!/usr/bin/env bash
# Bootstrap the coordinator's version of adi-lg and give it the terminal.
set -euo pipefail
shopt -s inherit_errexit

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

install_runtime() (
    local dashboard=$1 download checksum runtime
    download=$(mktemp -d)
    trap 'rm -rf -- "$download"' EXIT
    curl -fsSL "$dashboard/api/deployments/exporter-package.tar.gz" -o "$download/exporter-package.tar.gz"
    checksum=$(sha256sum "$download/exporter-package.tar.gz")
    runtime="$HOME/.local/share/labgrid-exporter/runtime/${checksum%% *}"
    mkdir -p "$runtime"
    (
        flock 9
        if [[ ! -x $runtime/venv/bin/adi-lg || ! -f $runtime/ready ]]; then
            python3 -m venv "$runtime/venv"
            "$runtime/venv/bin/python" -m pip install 'labgrid==26.0.1' "$download/exporter-package.tar.gz"
            touch "$runtime/ready"
        fi
    ) 9>"$runtime/install.lock" >&2
    printf '%s\n' "$runtime"
)

main() {
    local dashboard=${1-} tool runtime
    dashboard=${dashboard%/}
    [[ $dashboard =~ ^https?://([a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(:[0-9]+)?$ ]] ||
        die "Usage: bash install-exporter.sh https://your-dashboard"
    [[ $(uname -s) == Linux && -d /run/systemd/system && $EUID != 0 ]] ||
        die "Run on a Linux systemd host as a regular user with sudo access."
    for tool in curl sudo flock sha256sum; do
        command -v "$tool" >/dev/null || die "$tool is required."
    done

    if command -v apt-get >/dev/null &&
        ! dpkg-query -W -f='${Status}\n' python3-venv libiio0 2>/dev/null |
        awk '/^install ok installed$/ { installed++ } END { exit installed != 2 }'; then
        sudo apt-get update
        sudo apt-get install -y --no-install-recommends python3-venv libiio0
    fi
    python3 -c 'import ensurepip, sys, venv; sys.exit(sys.version_info < (3, 10))' ||
        die "Install Python 3.10 or newer with venv support, and libiio."

    runtime=$(install_runtime "$dashboard")
    exec "$runtime/venv/bin/adi-lg" setup-exporter --dashboard "$dashboard"
}

# Redirect only after Bash has parsed the entire installer from the pipe.
{ true </dev/tty; } 2>/dev/null || die "Run in an interactive terminal."
main "$@" </dev/tty
