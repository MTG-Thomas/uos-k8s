#!/bin/bash
# Launch ULP directly against the lab's external database. Its stock
# service pre-start would otherwise create a second, local database.
set -eo pipefail
: "${PGHOST:?}"
PGPORT=${PGPORT:-5432}
PGUSER=${PGUSER:-ulp-go}
PGPASSWORD_FILE=${PGPASSWORD_FILE:-/auth/password}
if [[ ! "$PGHOST" =~ ^[a-zA-Z0-9.-]+$ || ! "$PGPORT" =~ ^[1-9][0-9]{0,4}$ ||
      "$PGPORT" -gt 65535 || ! "$PGUSER" =~ ^[a-zA-Z0-9_-]+$ ]]; then
    echo 'Invalid ULP database settings' >&2
    exit 1
fi
source /usr/lib/ulp-go/scripts/envs.sh
set -u
if [[ -e "$ULP_TMP_DIR/.restore_status" ]]; then
    echo 'ULP restore marker present, verify recovery before starting' >&2
    exit 1
fi
# These files are normally populated at appliance boot. ULP validates the
# console model during its first database migration.
export APP_MODEL=UOSSERVER PRODUCT_NAME='UniFi OS Server' FIRMWARE_PLATFORM=linux-x64
echo "$APP_MODEL" > /usr/lib/app_model
echo "$PRODUCT_NAME" > /usr/lib/product_name
echo "$FIRMWARE_PLATFORM" > /usr/lib/platform
echo "UOSSERVER.0000000.v${APP_VERSION:?}.0000000.000000.0000" > /usr/lib/version
ulp init_dirs
rm -f "$ULP_WS_DIR/started"
install -d -m 0755 /etc/ulp-go
install -m 0640 -o root -g ulp-go /dev/null /etc/ulp-go/config.props
password=$(cat "$PGPASSWORD_FILE")
if [[ ! "$password" =~ ^[a-zA-Z0-9_-]+$ ]]; then
    echo 'Use a disposable base64url or hex lab password' >&2
    exit 1
fi
{
    printf 'db.name = ulp-go\ndb.host = %s\ndb.port = %s\n' "$PGHOST" "$PGPORT"
    printf 'db.encrypted = false\ndb.username = %s\ndb.password = %s\n' "$PGUSER" "$password"
} > /etc/ulp-go/config.props
unset password PGHOST PGUSER PGPASSWORD PGPASSWORD_FILE PGPORT
cd "$ULP_DATA_DIR"
export TMPDIR="$ULP_TMP_DIR" CAPTURE_DIR="$ULP_WS_DIR/activities_resource"
exec setpriv --reuid=ulp-go --regid=ulp-go --init-groups /usr/sbin/ulp-go-app --prop "$ULP_STATIC_DIR/config.props"
