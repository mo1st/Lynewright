#!/bin/sh
# Installs the Lynewright app helper for the current user, on Linux or in WSL.
#
#   curl -fsSL https://raw.githubusercontent.com/mo1st/Lynewright/main/apphelper/setup.sh | sh -s -- --server ADDRESS --code CODE
#
# From a folder with Lynewright:  sh apphelper/setup.sh --server ADDRESS --code CODE
# Update:     the same line without --code (the settings stay)
# Uninstall:  sh apphelper/setup.sh uninstall [--with-data] [--keep-apps]
#
# LYNEWRIGHT_ARCHIVE_URL can name another place to download the program from.
#
# Everything is in functions and starts with the last line, so a download that was cut off runs nothing.
set -eu

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

install_helper() {
    [ "$(uname -s)" = Linux ] || fail 'The app helper runs on Linux. On Windows run this line inside WSL (for example Ubuntu 24.04).'
    [ "$(id -u)" -ne 0 ] || fail 'Please run this as an ordinary user, without sudo. That is what keeps the computer safe.'

    python=
    for name in "${PYTHON:-python3}" python3.14 python3.13 python3.12; do
        if command -v "$name" >/dev/null 2>&1 && "$name" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
            python=$name
            break
        fi
    done
    [ -n "$python" ] || fail 'Python 3.12 or newer is needed. On Ubuntu 24.04 or Debian 13: sudo apt install python3 python3-venv'

    action=setup
    case "${1:-}" in
        setup|uninstall) action=$1; shift ;;
    esac

    # Next to this file when it is run from a folder, otherwise downloaded.
    root=
    case "$0" in
        */setup.sh|setup.sh) root=$(cd "$(dirname "$0")/.." && pwd) ;;
    esac
    if [ -z "$root" ] || [ ! -f "$root/apphelper/setup.py" ]; then
        command -v curl >/dev/null 2>&1 || fail 'curl is needed. On Ubuntu or Debian: sudo apt install curl'
        root=$(mktemp -d)
        trap 'rm -rf "$root"' EXIT INT TERM
        url=${LYNEWRIGHT_ARCHIVE_URL:-https://github.com/mo1st/Lynewright/archive/refs/heads/main.tar.gz}
        printf 'Downloading the program ...\n'
        curl -fsSL --proto '=https,file' "$url" -o "$root/source.tar.gz" || fail 'The program could not be downloaded. Check the internet connection of this computer.'
        tar -xzf "$root/source.tar.gz" -C "$root" --strip-components=1
        [ -f "$root/apphelper/setup.py" ] || fail 'This version of Lynewright has no app helper.'
    fi

    cd "$root"
    PYTHONDONTWRITEBYTECODE=1 "$python" -m apphelper "$action" "$@"
}

{ install_helper "$@"; }
