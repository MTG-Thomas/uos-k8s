#!/bin/bash
# Network 11 starts MongoDB "on demand" for the one-time migration. In the
# lab MongoDB runs under separate supervision. Record every request so the
# experiment shows what Java asks for; answer only a start or state query
# for MongoDB, and only after a database ping.
set -euo pipefail
echo "$(date -u +%FT%TZ) systemctl $*" >> /tmp/net11-systemctl.log
ping() { mongo 127.0.0.1:27117/ace --quiet --eval 'db.runCommand({ping:1}).ok' 2>/dev/null | grep -qx 1; }
args=("$@")
while [[ ${args[0]:-} == --* ]]; do args=("${args[@]:1}"); done
case "${args[0]:-}:${args[1]:-}" in
    start:mongod|start:unifi-mongodb|start:unifi-mongodb.service)
        ping && echo 'MongoDB is already running under separate supervision' ;;
    is-active:mongod|is-active:unifi-mongodb|is-active:unifi-mongodb.service)
        ping && echo active || { echo inactive; exit 3; } ;;
    *) echo 'Unsupported Network service management request' >&2; exit 1 ;;
esac
