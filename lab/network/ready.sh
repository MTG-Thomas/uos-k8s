#!/bin/bash
set -euo pipefail
if [[ ${BRIDGE_ROLE:-} == network ]]; then
    # Java talks to ULP directly as well as through Core.
    curl -fsS --max-time 10 http://127.0.0.1:9080/api/ucore/manifest |
        jq -e 'type == "object" and length > 0' >/dev/null
fi
# Network must identify itself and have a working database even when Core
# requires authentication. Never give the probe an owner session.
curl -fsS --max-time 10 http://127.0.0.1:8081/status |
    jq -e '.meta | .rc == "ok" and .server_running == true and
        .db_connected == true and .ucore_installation == true and
        (.uuid | type == "string" and length > 0)' >/dev/null
# Core's public endpoint is independent of Network. Its internal :11081
# handler calls Network back and can stall for 40 s on feature refresh.
# Confirm setup on first use in this container and after any state change.
# Record only that fact in the container's private runtime directory.
confirmed=${XDG_RUNTIME_DIR:-/run}/uos-network-setup
state=$(curl -kfsS --max-time 10 https://127.0.0.1/api/system |
    jq -er 'if has("deviceErrorCode") and .deviceErrorCode == null and
        ((.deviceState | . != "setup" and . != "updateAvailable") or
            (has("isSetup") | not) or .isSetup == true)
        then .deviceState else "invalid" end')
# An enrolled console reports updateAvailable in place of setup.
if [[ $state != setup && $state != updateAvailable && -d $confirmed ]]; then
    rmdir -- "$confirmed"
fi
proxy=$(curl -ksS --max-time 10 -w '\n%{http_code}' https://127.0.0.1/proxy/network/status)
status=${proxy##*$'\n'}
body=${proxy%$'\n'*}
case "$state:$status" in
    notSetup:200|ready:200)
        # An HTML fallback can return 200 before Core registers Network.
        jq -e '.meta | .rc == "ok" and (.uuid | type == "string" and length > 0)' <<<"$body" >/dev/null
        ;;
    setup:401|updateAvailable:401)
        # Never cache the auth response or any service health result.
        jq -e '(.error.code | tostring) == "401" and .error.message == "Unauthorized"' <<<"$body" >/dev/null
        if [[ ! -d $confirmed ]]; then
            curl -fsS --max-time 10 http://127.0.0.1:11081/api/system |
                jq -e '.isSetup == true' >/dev/null
            mkdir -m 0700 -- "$confirmed"
        fi
        ;;
    *) exit 1 ;;
esac
