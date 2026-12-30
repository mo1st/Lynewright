#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Writes the version of a release into the Windows and the macOS file, and the new checksums.
#   sh installers/set-version.sh v0.2.0    in the commit that gets this tag
#   sh installers/set-version.sh ''        afterwards, so that the files of the branch main follow main again
set -eu
[ "$#" -eq 1 ] || { echo 'Usage: sh installers/set-version.sh VERSION' >&2; exit 2; }
case "$1" in
    '') ;;
    *[!A-Za-z0-9._-]*) echo 'A version looks like v0.2.0.' >&2; exit 2 ;;
    v[0-9]*) ;;
    *) echo 'A version looks like v0.2.0.' >&2; exit 2 ;;
esac
cd "$(dirname "$0")"
write() { # file, start of the line, version, end of each line
    grep -q "^$2'[^']*'" "$1" || { echo "The line for the version is missing in $1." >&2; exit 1; }
    tr -d '\r' < "$1" | LC_ALL=C sed "s/^$2'[^']*'/$2'$3'/" | LC_ALL=C awk -v end="$4" '{ printf "%s%s", $0, end }' > "$1.new"
    cat "$1.new" > "$1"
    rm "$1.new"
}
sum() { printf '%s  %s\n' "$(sha256sum < "$1" | cut -d ' ' -f 1)" "$1"; }
# shellcheck disable=SC2016  # The dollar sign belongs to the text.
write windows/Install-Lynewright.cmd '\$Released = ' "$1" '\r\n'
write macos/Install-Lynewright.command 'released=' "$1" '\n'
{ sum windows/Install-Lynewright.cmd; sum macos/Install-Lynewright.command; } > SHA256SUMS
