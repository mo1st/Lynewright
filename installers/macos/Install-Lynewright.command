#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Installs Lynewright on a Mac. It looks for what is needed, explains what is missing, and then runs install.sh.
# To see every step without changing anything:  bash Install-Lynewright.command --plan
set -u

plan=0
case "${1:-}" in
    '') ;;
    --plan) plan=1 ;;
    *) printf 'Usage: bash Install-Lynewright.command [--plan]\n' >&2; exit 2 ;;
esac

# The version that this file belongs to, such as v0.2.0. installers/set-version.sh writes it at a release.
# Empty: this file comes from the branch main and follows it.
released='v0.2.1'
newest=${LYNEWRIGHT_INSTALL_NEWEST:-https://github.com/mo1st/Lynewright/releases/latest}
patience=${LYNEWRIGHT_INSTALL_PATIENCE:-60}
folder=${LYNEWRIGHT_DIR:-$HOME/lynewright}
# A program started with a double-click does not know these places.
PATH=$PATH:/usr/local/bin:/opt/homebrew/bin:/opt/podman/bin:$HOME/.docker/bin
export PATH

say() { printf '%s\n' "$*"; }
finish() {
    [ -z "${work:-}" ] || rm -rf "$work"
    if [ -t 0 ]; then printf '\nPress Return to close. '; read -r _; fi
}
trap finish EXIT
stop() { printf '\n%s\n' "$*"; exit 1; }
ask() {
    if [ "$plan" -eq 1 ]; then say "Would ask: $1"; return 0; fi
    printf '\n%s [yes/no] ' "$1"
    read -r answer || answer=
    case "$answer" in y|Y|yes|Yes|YES) return 0 ;; *) return 1 ;; esac
}
# Does something, or only says what it would do.
change() { if [ "$plan" -eq 1 ]; then say "Would run: $*"; else "$@"; fi; }
wait_for() {
    [ "$plan" -eq 0 ] || return 0
    tries=0
    while [ "$tries" -lt "$patience" ]; do
        if "$@" >/dev/null 2>&1; then return 0; fi
        tries=$((tries + 1)); sleep 3
    done
    return 1
}

# The first time a released file installs its own version. Later it brings the newest release.
choose_version() {
    ref=${LYNEWRIGHT_REF:-${released:-main}}
    if [ -z "${LYNEWRIGHT_REF:-}" ] && [ -n "$released" ] && [ -f "$folder/.env" ] && [ "$plan" -eq 0 ]; then
        ref=$(curl -fsSL -o /dev/null -w '%{url_effective}' "$newest") && ref=${ref##*/releases/tag/} || ref=
        case "$ref" in
            v[0-9]*) case "$ref" in *[!A-Za-z0-9._-]*) ref= ;; esac ;;
            *) ref= ;;
        esac
        [ -n "$ref" ] || stop 'The newest version of Lynewright could not be found. Check the internet connection, then start this file again. Nothing was changed.'
    fi
    export LYNEWRIGHT_REF=$ref
    script=${LYNEWRIGHT_INSTALL_SCRIPT:-https://raw.githubusercontent.com/mo1st/Lynewright/$ref/install.sh}
}

[ "$(uname -s)" = Darwin ] || stop 'This file is for a Mac. For Windows and Linux see installers/README.md.'
[ "$(id -u)" -ne 0 ] || stop 'Please start this without sudo.'

say 'Install Lynewright'
say ''
say 'Lynewright runs in containers, so it needs Docker Desktop or Podman Desktop.'
say 'Please know before you start: the part that builds and runs your own apps needs Linux.'
say 'It does not run on a Mac itself. Everything else works. To use apps, connect a Linux'
say 'computer or a Linux server later, in Lynewright under Apps > Computers.'

say ''
say '1. Git'
if xcode-select -p >/dev/null 2>&1 || { command -v git >/dev/null 2>&1 && [ "$(command -v git)" != /usr/bin/git ]; }; then
    say 'Git is there.'
else
    ask 'Git is missing. Apple gives it for free with its command line tools. Open the installer of Apple now?' || stop 'Without Git, Lynewright cannot be downloaded. Nothing was changed.'
    change xcode-select --install
    [ "$plan" -eq 1 ] || stop 'Finish the installer of Apple, then start this file again.'
fi

say ''
say '2. Docker or Podman'
docker_ready() { docker compose version && docker info; }
podman_ready() { podman info && podman compose version; }
if docker_ready >/dev/null 2>&1; then
    say 'Docker is running.'
elif command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    say 'Docker is installed but not running. Starting it. This can take a few minutes the first time.'
    change open -a Docker || stop 'Docker could not be started. Start it yourself, then start this file again.'
    wait_for docker_ready || stop 'Docker did not become ready. Open Docker Desktop, answer its questions, then start this file again.'
elif podman_ready >/dev/null 2>&1; then
    say 'Podman is running.'
elif command -v podman >/dev/null 2>&1; then
    say 'Podman is installed but not ready. Starting its small virtual computer.'
    change podman machine start
    wait_for podman_ready || stop 'Podman is not ready. Open Podman Desktop, set up the Podman machine and Compose there (Settings > Resources), then start this file again.'
else
    say 'Neither of them was found. Docker Desktop is the easier choice. It is free for persons and small'
    say 'companies; large companies must pay for it. Podman Desktop is free for everybody.'
    if ask 'Open the download page of Docker Desktop?'; then
        change open https://www.docker.com/products/docker-desktop/
    elif ask 'Open the download page of Podman Desktop?'; then
        change open https://podman-desktop.io/downloads
    fi
    [ "$plan" -eq 1 ] || stop 'Install and open it, then start this file again.'
fi

say ''
say '3. Lynewright'
port=
if [ -f "$folder/.env" ]; then
    say "Lynewright is already in $folder. It will be updated. Your lines and your password stay."
else
    port=${LYNEWRIGHT_PORT:-8080}
    first=$port
    while lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; do
        port=$((port + 1))
        [ "$port" -lt $((first + 100)) ] || stop "No free port was found from $first on."
    done
    export LYNEWRIGHT_PORT=$port
    if [ "$plan" -eq 0 ] && [ -z "${LYNEWRIGHT_ADMIN_EMAIL:-}" ]; then
        printf 'Email to sign in with. Nothing is sent to it (press Return for admin@example.com): '
        read -r email || email=
        [ -z "$email" ] || export LYNEWRIGHT_ADMIN_EMAIL=$email
    fi
fi
ask "Download and set up Lynewright in $folder? The first time takes 10 to 30 minutes." || stop 'Nothing was changed.'
choose_version
if [ "$plan" -eq 1 ]; then
    say "Would download $script and run it with sh"
    say "Would open http://localhost:${port:-8080}"
    say 'This was only the plan. Nothing was changed.'
    exit 0
fi
work=$(mktemp -d)
curl -fsSL "$script" -o "$work/install.sh" || stop 'Lynewright could not be downloaded. Check the internet connection, then start this file again.'
sh "$work/install.sh" </dev/null || stop 'The setup stopped. The lines above say why. You can start this file again.'

port=$(sed -n 's/^LYNEWRIGHT_PORT=//p' "$folder/.env" | tail -n 1)
say ''
say 'Lynewright is ready. If a password is shown above, write it down: it is shown only once.'
say "Address: http://localhost:$port"
say 'After a restart of the Mac, start this file again to start Lynewright.'
open "http://localhost:$port"
