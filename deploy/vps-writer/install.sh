#!/usr/bin/env bash
# Installs the managed-mode units. It prints its plan and asks twice. Run it as root, on the server, by hand.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
SETTINGS="${1:-$SCRIPT_DIR/settings.json}"
POLICY="${2:-$SCRIPT_DIR/policy.json}"
MANIFEST_DIR=/var/lib/lw-vps-writer-install
MANIFEST="$MANIFEST_DIR/manifest"
UNIT_DIR=/etc/systemd/system
CODE_DIR=/opt/lw-vps-writer/lib

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
action() { printf 'ACTION:'; printf ' %q' "$@"; printf '\n'; "$@"; }
confirm_install() {
    local answer
    printf '%s\nType INSTALL to continue: ' "$1"
    IFS= read -r answer || answer=""
    [[ "$answer" == INSTALL ]] || die "Cancelled. If files were already created, uninstall.sh removes them."
}

[[ "$(id -u)" == 0 ]] || die "Run this script as root."
[[ -f "$SETTINGS" ]] || die "Missing settings file: $SETTINGS (copy settings.example.json)."
[[ -f "$POLICY" ]] || die "Missing policy file: $POLICY (copy policy.template.json)."
[[ ! -e "$MANIFEST_DIR" ]] || die "Already installed. Run uninstall.sh first; it keeps the audit log and the backups."

WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT
SUMMARY="$(/usr/bin/python3 "$SCRIPT_DIR/render.py" --settings "$SETTINGS" --policy "$POLICY" --out "$WORK/units")" \
    || die "The settings or the policy were refused. Nothing was changed."
field() { /usr/bin/python3 -c 'import json,sys; print(json.loads(sys.argv[1])[sys.argv[2]])' "$SUMMARY" "$1"; }
WRITER_USER="$(field writer_user)"
SIGNED="$(field signed_approvals)"
API_UID="$(field api_uid)"
mapfile -t FILES < <(cd "$WORK/units" && find . -type f -printf '%P\n' | LC_ALL=C sort)

for path in /etc/lw-vps-writer /etc/lw-vps-approval /opt/lw-vps-writer /var/spool/lw-vps-snapshots \
    "${FILES[@]/#/$UNIT_DIR/}"; do
    [[ ! -e "$path" && ! -L "$path" ]] || die "Refusing to overwrite an existing path: $path"
done

printf '%s\n' "" "PLAN" \
    "  create the system groups lw-vps-writer and lw-vps-snapshots (no member is added);" \
    "  copy backend/app/services/vps_access/*.py to $CODE_DIR, owned by root;" \
    "  install $POLICY as /etc/lw-vps-writer/policy.json, owned by root;" \
    "  create /var/spool/lw-vps-snapshots for the test copies, owned by $WRITER_USER;" \
    "  install these systemd files in $UNIT_DIR:"
printf '    %s\n' "${FILES[@]}"
if [[ "$SIGNED" == True ]]; then
    printf '%s\n' "  create an approval key in /etc/lw-vps-writer (root) and /etc/lw-vps-approval (user id $API_UID);"
fi
printf '%s\n' "  start only the three sockets, after a second question." \
    "It does NOT touch the reader, containers, compose files, sudoers, SSH or any existing unit." \
    "" "These project folders become visible to the writer (BindPaths = writable):"
grep -E '^Bind' "$WORK/units/lw-vps-writer.service.d/projects.conf" || printf '%s\n' "none: every project is read-only"
printf '%s\n' "" "The policy that decides what is allowed:"
cat -- "$POLICY"
printf '\n'
confirm_install "Create the files listed above? Nothing starts yet."

action install -d -o root -g root -m 0700 "$MANIFEST_DIR"
: > "$MANIFEST"
for group in lw-vps-writer lw-vps-snapshots; do
    if ! getent group "$group" >/dev/null; then
        printf 'group %s\n' "$group" >> "$MANIFEST"
        action groupadd --system "$group"
    fi
    [[ -z "$(getent group "$group" | cut -d: -f4)" ]] || die "Group $group has members. Remove them first."
done
for path in /etc/lw-vps-writer /etc/lw-vps-approval /opt/lw-vps-writer /var/spool/lw-vps-snapshots; do
    printf 'dir %s\n' "$path" >> "$MANIFEST"
done
for name in "${FILES[@]}"; do printf 'unit %s\n' "$name" >> "$MANIFEST"; done

action install -d -o root -g root -m 0755 /etc/lw-vps-writer /opt/lw-vps-writer "$CODE_DIR" "$CODE_DIR/app" \
    "$CODE_DIR/app/services" "$CODE_DIR/app/services/vps_access"
action install -o root -g root -m 0644 /dev/null "$CODE_DIR/app/__init__.py"
action install -o root -g root -m 0644 /dev/null "$CODE_DIR/app/services/__init__.py"
action install -o root -g root -m 0644 "$REPO_ROOT"/backend/app/services/vps_access/*.py "$CODE_DIR/app/services/vps_access/"
action install -o root -g root -m 0644 "$POLICY" /etc/lw-vps-writer/policy.json
action install -d -o "$WRITER_USER" -g lw-vps-snapshots -m 2750 /var/spool/lw-vps-snapshots
if [[ "$SIGNED" == True ]]; then
    printf 'ACTION: create the approval key\n'
    (umask 077 && head -c 48 /dev/urandom | base64 -w0 > /etc/lw-vps-writer/approval.key)
    action install -d -o root -g root -m 0755 /etc/lw-vps-approval
    action install -o "$API_UID" -g root -m 0400 /etc/lw-vps-writer/approval.key /etc/lw-vps-approval/approval.key
fi
for name in "${FILES[@]}"; do
    action install -D -o root -g root -m 0644 "$WORK/units/$name" "$UNIT_DIR/$name"
done
action systemd-analyze verify "$UNIT_DIR/lw-vps-writer.service" "$UNIT_DIR/lw-vps-writer.socket" \
    "$UNIT_DIR/lw-vps-sandbox.socket" "$UNIT_DIR/lw-vps-actions.socket" || printf 'WARNING: read the messages above before you start the units.\n'
action systemctl daemon-reload

confirm_install "Everything is installed and stopped. Start the three sockets now?"
action systemctl enable --now lw-vps-sandbox.socket lw-vps-actions.socket lw-vps-writer.socket
printf '%s\n' "Done. The MCP service does not use the writer until you apply compose.vps-writer.override.yml."
