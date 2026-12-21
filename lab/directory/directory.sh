#!/bin/bash
# unifi-directory beside ULP in the identity pod. The appliance enables it at
# boot; Core proxies /api/idp/sso/ and /api/idp/scim/v2/ to it and ULP calls it
# for Admins & Users > Directory (LDAP, Active Directory, Entra ID, Google).
# Its stock pre-start would create a local database through sudo and peer
# authentication. Use the lab's PostgreSQL with a password instead.
set -eo pipefail
: "${PGHOST:?}"
PGPORT=${PGPORT:-5432}
if [[ ! "$PGHOST" =~ ^[a-zA-Z0-9.-]+$ || ! "$PGPORT" =~ ^[1-9][0-9]{0,4}$ || "$PGPORT" -gt 65535 ]]; then
    echo 'Invalid directory database settings' >&2
    exit 1
fi
source /usr/lib/unifi-directory/scripts/envs.sh
set -u
if [[ -e "$DIRECTORY_TMP_DIR/.restore_status" ]]; then
    echo 'Directory restore marker present, verify recovery before starting' >&2
    exit 1
fi
password=$(cat /auth/password)
if [[ ! "$password" =~ ^[a-f0-9]{64}$ ]]; then
    echo 'Expected a hex lab password' >&2
    exit 1
fi
# The vendor's init_dirs, without its recursive ownership changes: the data
# directory is this container's subPath of the identity claim.
install -d -o unifi-directory -g unifi-directory -m 0755 \
    "$DIRECTORY_DATA_DIR" "$DIRECTORY_LOG_DIR" "$DIRECTORY_WS_DIR"
if [[ -L "$DIRECTORY_TMP_DIR" ]]; then
    rm -f -- "$DIRECTORY_TMP_DIR"
fi
[[ -d "$DIRECTORY_TMP_DIR" ]] || mkdir -m 0755 -- "$DIRECTORY_TMP_DIR"
chown unifi-directory:unifi-directory "$DIRECTORY_TMP_DIR"
chmod go-w "$DIRECTORY_TMP_DIR"
# The application reads /etc/unifi-directory/config.props over its packaged
# properties. That directory is a memory-backed emptyDir.
install -d -m 0755 /etc/unifi-directory
install -m 0640 -o root -g unifi-directory /dev/null /etc/unifi-directory/config.props
{
    printf 'db.name = unifi-directory\ndb.host = %s\ndb.port = %s\n' "$PGHOST" "$PGPORT"
    printf 'db.encrypted = false\ndb.username = unifi-directory\ndb.password = %s\n' "$password"
} > /etc/unifi-directory/config.props
unset password PGHOST PGPORT
# The directory registers its ULP strategy at start, so wait for ULP's socket.
until [[ -S /run/ulp-go/jsonrpc.sock ]]; do
    [[ -n ${waited:-} ]] || echo 'Waiting for ULP'
    waited=1
    sleep 2
done
cd "$DIRECTORY_DATA_DIR"
export TMPDIR="$DIRECTORY_TMP_DIR"
exec setpriv --reuid=unifi-directory --regid=unifi-directory --init-groups \
    /usr/sbin/unifi-directory-app --prop "$DIRECTORY_STATIC_DIR/config.props"
