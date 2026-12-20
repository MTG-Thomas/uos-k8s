#!/bin/bash
# Network asks for "start" even with db.mongo.local=false. An already running
# external server satisfies that one idempotent request. Never manage processes.
set -euo pipefail
if [[ $# == 2 && $1 == start && $2 == mongod ]]; then
    mongo 127.0.0.1:27117/ace --quiet --eval 'db.runCommand({ping:1}).ok' | grep -qx 1
    echo 'MongoDB is already running under separate supervision'
else
    echo 'Unsupported Network service management request' >&2
    exit 1
fi
