#!/usr/bin/env bash
set -euo pipefail

MANIFEST=/var/lib/lw-vps-reader-install/manifest.json
PURGE_AUDIT=false
[[ "${1:-}" == "--purge-audit" ]] && PURGE_AUDIT=true
[[ $# -le 1 ]] || { printf 'Usage: %s [--purge-audit]\n' "$0" >&2; exit 2; }
[[ "$(id -u)" == 0 ]] || { printf 'Run this script as root.\n' >&2; exit 1; }
[[ -e "$MANIFEST" ]] || { printf 'No VPS reader install manifest; already uninstalled.\n'; exit 0; }

READER_USER_CREATED="$(/usr/bin/python3 - "$MANIFEST" <<'PY'
import json, sys
allowed = {
    "/etc/lw-vps-reader", "/opt/lw-vps-reader", "/var/spool/lw-vps-export",
    "/var/lib/lw-vps-fixture", "/var/lib/lw-vps-fixture-outside",
    "/etc/systemd/system/lw-vps-reader.service", "/etc/systemd/system/lw-vps-reader.socket",
    "/home/lynewright/.config/systemd/user/lw-vps-export.service",
    "/home/lynewright/.config/systemd/user/lw-vps-export.timer",
    "/var/lib/lw-vps-reader-install/manifest.json",
}
with open(sys.argv[1], encoding="utf-8") as stream:
    value = json.load(stream)
if value.get("version") != 1 or type(value.get("reader_user_created")) is not bool:
    raise SystemExit("Invalid VPS reader manifest")
paths = value.get("created_paths")
if not isinstance(paths, list) or any(path not in allowed for path in paths) or len(paths) != len(set(paths)):
    raise SystemExit("VPS reader manifest contains an unexpected path")
print("true" if value["reader_user_created"] else "false")
PY
)"
mapfile -t MANIFEST_PATHS < <(/usr/bin/python3 - "$MANIFEST" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    for path in json.load(stream)["created_paths"]:
        print(path)
PY
)

printf '%s\n' 'ACTION: stop and disable only the VPS reader units'
systemctl disable --now lw-vps-reader.service lw-vps-reader.socket >/dev/null 2>&1 || true
if id lynewright >/dev/null 2>&1; then
    DEPLOY_UID="$(id -u lynewright)"
    runuser -u lynewright -- env "HOME=/home/lynewright" "XDG_RUNTIME_DIR=/run/user/$DEPLOY_UID" \
        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$DEPLOY_UID/bus" systemctl --user disable --now \
        lw-vps-export.timer lw-vps-export.service >/dev/null 2>&1 || true
fi

for path in "${MANIFEST_PATHS[@]}"; do
    case "$path" in
        /etc/systemd/system/lw-vps-reader.service|/etc/systemd/system/lw-vps-reader.socket|\
        /home/lynewright/.config/systemd/user/lw-vps-export.service|/home/lynewright/.config/systemd/user/lw-vps-export.timer|\
        /var/lib/lw-vps-reader-install/manifest.json)
            printf 'ACTION: rm -f %s\n' "$path"
            rm -f -- "$path"
            ;;
        /etc/lw-vps-reader|/opt/lw-vps-reader|/var/spool/lw-vps-export|\
        /var/lib/lw-vps-fixture|/var/lib/lw-vps-fixture-outside)
            printf 'ACTION: rm -rf %s\n' "$path"
            rm -rf -- "$path"
            ;;
        *) printf 'Unexpected manifest path: %s\n' "$path" >&2; exit 1 ;;
    esac
done

if [[ "$READER_USER_CREATED" == true ]] && getent passwd lw-vps-reader >/dev/null; then
    printf '%s\n' 'ACTION: userdel lw-vps-reader'
    userdel lw-vps-reader
fi
if [[ "$PURGE_AUDIT" == true ]]; then
    printf '%s\n' 'ACTION: purge /var/lib/lw-vps-reader audit state'
    rm -rf -- /var/lib/lw-vps-reader
else
    printf '%s\n' 'Keeping /var/lib/lw-vps-reader/audit.sqlite3; pass --purge-audit to remove it.'
fi
rmdir /var/lib/lw-vps-reader-install 2>/dev/null || true
systemctl daemon-reload
printf '%s\n' 'VPS reader dedicated files and units removed.'
