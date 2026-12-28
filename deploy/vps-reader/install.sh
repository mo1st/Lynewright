#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
MANIFEST_DIR=/var/lib/lw-vps-reader-install
MANIFEST="$MANIFEST_DIR/manifest.json"
READER_USER=lw-vps-reader
READER_USER_CREATED=false

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
action() { printf 'ACTION:'; printf ' %q' "$@"; printf '\n'; "$@"; }
confirm_install() {
    local answer
    printf '%s\n' "$1"
    printf 'Type INSTALL to continue: '
    IFS= read -r answer
    [[ "$answer" == INSTALL ]] || die "Installation cancelled. Use uninstall.sh to reverse any completed preparation steps."
}

[[ "$(id -u)" == 0 ]] || die "Run this script as root."
id lynewright >/dev/null 2>&1 || die "The lynewright account is required."
[[ ! -e "$MANIFEST_DIR" ]] || die "An install manifest directory already exists; inspect it before continuing."

for path in /etc/lw-vps-reader /opt/lw-vps-reader /var/spool/lw-vps-export \
    /var/lib/lw-vps-fixture /var/lib/lw-vps-fixture-outside \
    /etc/systemd/system/lw-vps-reader.service /etc/systemd/system/lw-vps-reader.socket \
    /home/lynewright/.config/systemd/user/lw-vps-export.service \
    /home/lynewright/.config/systemd/user/lw-vps-export.timer; do
    [[ ! -e "$path" && ! -L "$path" ]] || die "Refusing to overwrite existing path: $path"
done
for directory in /home/lynewright/.config /home/lynewright/.config/systemd /home/lynewright/.config/systemd/user; do
    [[ ! -L "$directory" ]] || die "Refusing a symlink in the user unit path: $directory"
done
[[ -d /home/lynewright/.config/systemd/user ]] || die "The account's user-unit directory must already exist."

if getent passwd "$READER_USER" >/dev/null; then
    [[ "$(id -gn "$READER_USER")" == "$READER_USER" && "$(id -Gn "$READER_USER")" == "$READER_USER" ]] \
        || die "$READER_USER already exists with groups other than its private group."
    [[ "$(getent passwd "$READER_USER" | cut -d: -f6-7)" == "/nonexistent:/usr/sbin/nologin" ]] \
        || die "$READER_USER exists with an unexpected home or shell."
else
    getent group "$READER_USER" >/dev/null && die "The private group name is already in use."
    READER_USER_CREATED=true
fi

if grep -R -F '<YOU DECIDE' "$SCRIPT_DIR/policy.template.json" >/dev/null; then
    die "Resolve every <YOU DECIDE> placeholder in policy.template.json first. No changes were made."
fi
for source in "$SCRIPT_DIR/lw-vps-reader.service" "$SCRIPT_DIR/lw-vps-reader.socket" \
    "$SCRIPT_DIR/lw-vps-export.service" "$SCRIPT_DIR/lw-vps-export.timer" \
    "$SCRIPT_DIR/policy.template.json" "$REPO_ROOT/tools/vps_spool_export.py"     "$REPO_ROOT/backend/app/services/vps_access/reader_service.py"; do
    [[ -f "$source" ]] || die "Missing source file: $source"
done

printf '%s\n' \
    "ACTION: create lw-vps-reader with its own primary group (or validate its current identity);" \
    "ACTION: create /var/spool/lw-vps-export and the fake canary fixtures under /var/lib;" \
    "ACTION: copy backend/app/__init__.py, backend/app/services/__init__.py, and vps_access/*.py" \
    "        to /opt/lw-vps-reader/lib with root ownership, directories 0755, files 0644;" \
    "ACTION: copy tools/vps_spool_export.py and policy.template.json to their dedicated paths;" \
    "ACTION: install lw-vps-reader.service/.socket and lw-vps-export.service/.timer;" \
    "ACTION: enable lw-vps-reader.socket and lw-vps-export.timer only after the final INSTALL prompt;" \
    "ACTION: write the reversible manifest to /var/lib/lw-vps-reader-install/manifest.json;" \
    "NEVER: touch sshd, sudoers, /home/lynewright/.ssh, existing containers, compose files, or existing units."
confirm_install "Preparation will write only the dedicated reader paths listed above."

action install -d -o root -g root -m 0700 "$MANIFEST_DIR"
printf 'ACTION: write reversible install manifest\n'
/usr/bin/python3 - "$MANIFEST" "$READER_USER_CREATED" <<'PY'
import json, os, sys
manifest, created = sys.argv[1], sys.argv[2] == "true"
paths = [
    "/etc/lw-vps-reader", "/opt/lw-vps-reader", "/var/spool/lw-vps-export",
    "/var/lib/lw-vps-fixture", "/var/lib/lw-vps-fixture-outside",
    "/etc/systemd/system/lw-vps-reader.service", "/etc/systemd/system/lw-vps-reader.socket",
    "/home/lynewright/.config/systemd/user/lw-vps-export.service",
    "/home/lynewright/.config/systemd/user/lw-vps-export.timer",
    "/var/lib/lw-vps-reader-install/manifest.json",
]
with open(manifest, "x", encoding="utf-8") as stream:
    json.dump({"version": 1, "reader_user_created": created, "created_paths": paths}, stream, sort_keys=True)
    stream.write("\n")
os.chmod(manifest, 0o600)
PY

if [[ "$READER_USER_CREATED" == true ]]; then
    action useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --user-group "$READER_USER"
fi
action install -d -o lynewright -g lw-vps-reader -m 2750 /var/spool/lw-vps-export
action install -d -o root -g root -m 0755 /var/lib/lw-vps-fixture /var/lib/lw-vps-fixture/sub
action install -d -o root -g root -m 0755 /var/lib/lw-vps-fixture-outside
printf 'ACTION: write fixed fake canary fixtures\n'
printf 'LW-CANARY-PUBLIC\n' > /var/lib/lw-vps-fixture/canary.txt
printf 'LW-CANARY-FAKE-SECRET\n' > /var/lib/lw-vps-fixture/.env
printf 'LW-CANARY-OUTSIDE\n' > /var/lib/lw-vps-fixture-outside/outside.txt
chmod 0644 /var/lib/lw-vps-fixture/canary.txt /var/lib/lw-vps-fixture/.env /var/lib/lw-vps-fixture-outside/outside.txt
action ln -s /etc/hostname /var/lib/lw-vps-fixture/link-out
action ln /var/lib/lw-vps-fixture-outside/outside.txt /var/lib/lw-vps-fixture/hard-out

action install -d -o root -g root -m 0755 /etc/lw-vps-reader /opt/lw-vps-reader/lib/app/services/vps_access
action install -d -o root -g root -m 0755 /opt/lw-vps-reader/lib/app/services
# The repo uses namespace packages (no backend/app/__init__.py); install empty package markers.
action install -m 0644 /dev/null /opt/lw-vps-reader/lib/app/__init__.py
action install -m 0644 /dev/null /opt/lw-vps-reader/lib/app/services/__init__.py
for source in "$REPO_ROOT"/backend/app/services/vps_access/*.py; do
    action install -m 0644 "$source" "/opt/lw-vps-reader/lib/app/services/vps_access/$(basename "$source")"
done
action install -m 0644 "$REPO_ROOT/tools/vps_spool_export.py" /opt/lw-vps-reader/vps_spool_export.py
action install -m 0644 "$SCRIPT_DIR/policy.template.json" /etc/lw-vps-reader/policy.json
if grep -R -F '<YOU DECIDE' /etc/lw-vps-reader/policy.json >/dev/null; then
    die "Installed policy still contains an <YOU DECIDE> placeholder. Use uninstall.sh to roll back."
fi
action install -m 0644 "$SCRIPT_DIR/lw-vps-reader.service" /etc/systemd/system/lw-vps-reader.service
action install -m 0644 "$SCRIPT_DIR/lw-vps-reader.socket" /etc/systemd/system/lw-vps-reader.socket
action install -m 0644 "$SCRIPT_DIR/lw-vps-export.service" /home/lynewright/.config/systemd/user/lw-vps-export.service
action install -m 0644 "$SCRIPT_DIR/lw-vps-export.timer" /home/lynewright/.config/systemd/user/lw-vps-export.timer
action chown lynewright:lynewright /home/lynewright/.config/systemd/user/lw-vps-export.service /home/lynewright/.config/systemd/user/lw-vps-export.timer
action chown -R root:root /opt/lw-vps-reader
action chmod -R a+rX,go-w /opt/lw-vps-reader
action systemctl daemon-reload

confirm_install "The policy, fixtures, code, and units are installed but inactive. Starting adds only the reader socket and exporter timer."
action systemctl enable --now lw-vps-reader.socket
DEPLOY_UID="$(id -u lynewright)"
action runuser -u lynewright -- env "HOME=/home/lynewright" "XDG_RUNTIME_DIR=/run/user/$DEPLOY_UID" \
    "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$DEPLOY_UID/bus" systemctl --user daemon-reload
action runuser -u lynewright -- env "HOME=/home/lynewright" "XDG_RUNTIME_DIR=/run/user/$DEPLOY_UID" \
    "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$DEPLOY_UID/bus" systemctl --user enable --now lw-vps-export.timer
printf '%s\n' "Reader preparation complete. No production MCP container was changed."
