#!/usr/bin/env bash
# Removes what install.sh created. The audit log and the backups stay unless --purge-state is given.
set -euo pipefail

MANIFEST_DIR=/var/lib/lw-vps-writer-install
MANIFEST="$MANIFEST_DIR/manifest"
UNIT_DIR=/etc/systemd/system
PURGE=false
[[ $# -le 1 ]] || { printf 'Usage: %s [--purge-state]\n' "$0" >&2; exit 2; }
if [[ $# -eq 1 ]]; then
    [[ "$1" == --purge-state ]] || { printf 'Usage: %s [--purge-state]\n' "$0" >&2; exit 2; }
    PURGE=true
fi
[[ "$(id -u)" == 0 ]] || { printf 'Run this script as root.\n' >&2; exit 1; }
[[ -f "$MANIFEST" ]] || { printf 'Not installed: no manifest.\n'; exit 0; }

printf '%s\n' "ACTION: stop and disable the writer, sandbox and action units"
systemctl disable --now lw-vps-writer.socket lw-vps-sandbox.socket lw-vps-actions.socket >/dev/null 2>&1 || true
systemctl stop lw-vps-writer.service 'lw-vps-sandbox@*.service' 'lw-vps-actions@*.service' >/dev/null 2>&1 || true

while read -r kind value; do
    case "$kind $value" in
        "group lw-vps-writer"|"group lw-vps-snapshots")
            printf 'ACTION: groupdel %s\n' "$value"
            groupdel "$value" 2>/dev/null || true ;;
        "dir /etc/lw-vps-writer"|"dir /etc/lw-vps-approval"|"dir /opt/lw-vps-writer"|"dir /var/spool/lw-vps-snapshots")
            printf 'ACTION: rm -rf %s\n' "$value"
            rm -rf -- "$value" ;;
        "unit lw-vps-writer.socket"|"unit lw-vps-writer.service"|"unit lw-vps-sandbox.socket"|\
        "unit lw-vps-sandbox@.service"|"unit lw-vps-actions.socket"|"unit lw-vps-actions@.service"|\
        "unit lw-vps-writer.service.d/projects.conf"|"unit lw-vps-writer.service.d/signed-approvals.conf"|\
        "unit lw-vps-actions@.service.d/signed-approvals.conf")
            printf 'ACTION: rm -f %s\n' "$UNIT_DIR/$value"
            rm -f -- "${UNIT_DIR:?}/$value" ;;
        *) printf 'Unexpected manifest line, left alone: %s %s\n' "$kind" "$value" >&2 ;;
    esac
done < "$MANIFEST"
rmdir "$UNIT_DIR/lw-vps-writer.service.d" "$UNIT_DIR/lw-vps-actions@.service.d" 2>/dev/null || true
if [[ "$PURGE" == true ]]; then
    printf '%s\n' "ACTION: delete the audit log and all backups"
    rm -rf -- /var/lib/lw-vps-writer /var/lib/lw-vps-actions
else
    printf '%s\n' "Kept: /var/lib/lw-vps-writer (audit log, backups) and /var/lib/lw-vps-actions. Use --purge-state to delete them."
fi
rm -rf -- "$MANIFEST_DIR"
systemctl daemon-reload
printf '%s\n' "Removed. Also remove compose.vps-writer.override.yml from your MCP service."
