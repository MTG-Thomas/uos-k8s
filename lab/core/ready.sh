#!/bin/bash
set -euo pipefail
# Readiness covers what Core serves through nginx. Do not probe the internal
# :11081/api/system: in the split layout it waits on Network, and on Talos
# every ~15 minutes it stalled for 40 s while a Network API thread held an
# expiring cached value and refreshed it over HTTP. The HTTPS /api/system is
# answered by the same Core process without that round trip (4-14 ms during
# the stalls of 2026-12-19). See docs/talos.md.
code=$(curl -ksS --max-time 10 -o /dev/null -w '%{http_code}' https://127.0.0.1/api/ping)
[[ $code == 204 || $code == 200 ]]
curl -kfsS --max-time 10 https://127.0.0.1/api/system | jq -e 'type == "object" and length > 0' >/dev/null
