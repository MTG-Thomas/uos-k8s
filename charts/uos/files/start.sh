#!/bin/bash
set -euo pipefail
if [[ ! -f /sys/fs/cgroup/cgroup.controllers || ! -w /sys/fs/cgroup/cgroup.procs ]]; then
    echo "A delegated writable cgroup v2 subtree is required. Check the RuntimeClass." >&2
    exit 1
fi
UOS_UUID=$(cat /data/uos_uuid)
export UOS_UUID
chmod 1777 /tmp
exec /root/uos-entrypoint.sh
