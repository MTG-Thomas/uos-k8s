#!/bin/bash
set -euo pipefail
test -f /data/ulp-go/ws/started
test -S /run/ulp-go/jsonrpc.sock
test "$(curl --max-time 3 -sS -o /dev/null -w '%{http_code}' \
    'http://127.0.0.1:9080/api/ucore/manifest?featuresObject=true')" = 200
