#!/bin/bash
# Network 11 asks systemd to start MongoDB for its one-time migration and to
# stop it afterwards. MongoDB runs under separate supervision here. Answer a
# start or state query only after a ping, and accept a stop as a no-op so
# the separately supervised server keeps running. Refuse everything else.
set -euo pipefail
ping() { mongo 127.0.0.1:27117/ace --quiet --eval 'db.runCommand({ping:1}).ok' 2>/dev/null | grep -qx 1; }
args=("$@")
while [[ ${args[0]:-} == --* ]]; do args=("${args[@]:1}"); done
[[ ${#args[@]} == 2 ]] || { echo 'Unsupported Network service management request' >&2; exit 1; }
case "${args[1]%.service}" in mongod|mongodb|unifi-mongodb) ;; *)
    echo 'Unsupported Network service management request' >&2; exit 1 ;;
esac
case "${args[0]}" in
    start) ping && echo 'MongoDB is already running under separate supervision' ;;
    is-active) if ping; then echo active; else echo inactive; exit 3; fi ;;
    stop) echo 'MongoDB stays under separate supervision' ;;
    *) echo 'Unsupported Network service management request' >&2; exit 1 ;;
esac
