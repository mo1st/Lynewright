#!/bin/sh
# Give nginx the container's own DNS servers, so it can look service names up again
# while running. The address differs between Podman, Docker and each network.
set -eu
servers=$(awk '$1=="nameserver" { print ($2 ~ /:/) ? "[" $2 "]" : $2 }' "${RESOLV_CONF:-/etc/resolv.conf}" | tr '\n' ' ')
[ -n "$servers" ] || { echo "dashboard: no DNS server in resolv.conf" >&2; exit 1; }
echo "resolver ${servers}valid=5s;" > "${RESOLVER_CONF:-/etc/nginx/conf.d/00-resolver.conf}"
