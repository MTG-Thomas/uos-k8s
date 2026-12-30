#!/bin/bash
# Run with bash and jq. Exercise the shipped script without a console or account.
set -euo pipefail
cd "$(dirname "$0")/.."
export BRIDGE_ROLE=network
XDG_RUNTIME_DIR=$(mktemp -d)
export XDG_RUNTIME_DIR
trap 'rm -rf -- "$XDG_RUNTIME_DIR"' EXIT

curl() {
    case "${!#}" in
        http://127.0.0.1:9080/api/ucore/manifest) echo "$manifest" ;;
        http://127.0.0.1:8081/status) echo "$network" ;;
        https://127.0.0.1/api/system) echo "$system" ;;
        http://127.0.0.1:11081/api/system)
            echo called >>"$XDG_RUNTIME_DIR/calls"
            [[ $internal != timeout ]] || return 28
            echo "$internal" ;;
        https://127.0.0.1/proxy/network/status)
            [[ $status != timeout ]] || return 28
            [[ "$*" == *'%{http_code}'* ]] || return 1
            printf '%s\n%s' "$body" "$status" ;;
        *) return 1 ;;
    esac
}
export -f curl
export manifest network system internal body status
manifest='{"apps":[{}]}'
network='{"meta":{"rc":"ok","server_running":true,"db_connected":true,"ucore_installation":true,"uuid":"sample"}}'
internal='{"isSetup":true}'
fresh='{"deviceErrorCode":null,"deviceState":"notSetup"}'
claimed='{"deviceErrorCode":null,"deviceState":"setup"}'
public='{"meta":{"rc":"ok","uuid":"sample"}}'
denied='{"error":{"code":401,"message":"Unauthorized"}}'

check() {
    local observed=fail
    system=$2 status=$3 body=$4
    if bash lab/network/ready.sh 2>/dev/null; then observed=pass; fi
    if [[ $1 != "$observed" ]]; then
        echo "Unexpected $observed for $5" >&2
        exit 1
    fi
}

check pass "$fresh" 200 "$public" fresh
check pass "${fresh/notSetup/ready}" 200 "$public" ready
check fail "$fresh" 200 '<html>starting</html>' fallback
check fail "$fresh" 401 "$denied" premature-auth
check fail "${fresh/notSetup/settingUp}" 200 "$public" enrolling
check fail "${fresh/notSetup/settingUp}" 401 "$denied" enrolling-auth
internal='{"isSetup":false}' check fail "$claimed" 401 "$denied" unconfirmed
internal='{}' check fail "$claimed" 401 "$denied" missing-confirmation
internal=timeout check fail "$claimed" 401 "$denied" initial-timeout
check pass "$claimed" 401 "$denied" claimed
internal=timeout check pass "$claimed" 401 "$denied" internal-refresh-stall
[[ $(wc -l <"$XDG_RUNTIME_DIR/calls") == 4 ]]
check fail '{"deviceErrorCode":null,"deviceState":"setup","isSetup":false}' 401 "$denied" contradictory
internal=timeout check fail "$claimed" 401 "$denied" recheck-after-contradiction
check pass "$claimed" 401 "$denied" confirmed-again
check fail "$claimed" 200 "$public" unexpected-public-access
check fail "$claimed" 401 '{}' wrong-body
check fail "$claimed" 503 "$denied" unavailable
check fail "$claimed" timeout "$denied" timeout
check fail "${claimed/null/42}" 401 "$denied" console-error
# An enrolled console reports a pending update in place of setup.
pending=${claimed/setup/updateAvailable}
check pass "$claimed" 401 "$denied" before-update
internal=timeout check pass "$pending" 401 "$denied" update-keeps-confirmation
internal=timeout check pass "$claimed" 401 "$denied" update-finished
check fail "$pending" 200 "$public" update-public-access
check fail "$pending" 401 '{}' update-wrong-body
check fail "${pending/null/42}" 401 "$denied" update-error
internal='{"isSetup":false}' check fail "$pending" 401 "$denied" update-unconfirmed
check fail "${pending/\}/,\"isSetup\":false\}}" 401 "$denied" update-contradictory
check pass "$pending" 401 "$denied" update-confirmed
check pass "$fresh" 200 "$public" reset
internal='{"isSetup":false}' check fail "$claimed" 401 "$denied" recheck-after-reset
check pass "$claimed" 401 "$denied" reclaimed
manifest='{}' check fail "$claimed" 401 "$denied" missing-identity
network="${network/true/false}" check fail "$claimed" 401 "$denied" stopped
network="${network/db_connected\":true/db_connected\":false}" check fail "$claimed" 401 "$denied" database
network="${network/sample/}" check fail "$claimed" 401 "$denied" missing-uuid
echo 'PASS Network readiness before, during and after enrollment'
