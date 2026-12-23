#!/bin/bash
set -euo pipefail
cd /usr/share/unifi-core/app
export USER=root GROUP=root APP_MODEL=UOSSERVER PRODUCT_NAME='UniFi OS Server' FIRMWARE_PLATFORM=linux-x64
mkdir -p /data/unifi-core/{config/{http,overrides},logs,firmware} /run/{unifi-core,dbus,lock} /persistent/.config /var/cache/nginx
if [[ ! -e /data/uos_uuid ]]; then
    if [[ -e /data/unifi-core/.initialized ]]; then
        echo "Missing retained console identity" >&2
        exit 1
    fi
    python3 -c 'import uuid; print(uuid.uuid5(uuid.NAMESPACE_URL, uuid.uuid4().urn))' > /data/uos_uuid
fi
grep -Eq '^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' /data/uos_uuid
touch /data/unifi-core/.initialized
UOS_UUID=$(cat /data/uos_uuid)
export UOS_UUID
echo "$APP_MODEL" > /usr/lib/app_model
echo "$PRODUCT_NAME" > /usr/lib/product_name
echo "$FIRMWARE_PLATFORM" > /usr/lib/platform
echo "UOSSERVER.0000000.v$APP_VERSION.0000000.000000.0000" >/usr/lib/version
set -a
. /etc/default/unifi-core
. /etc/default/unifi-core_advanced
set +a
export NODE_CONFIG='{"discovery":{"discoveryClientUrl":"http://127.0.0.1:11002"}}'
(umask 077; jq -n --rawfile pw /auth/password --arg host "$PGHOST" \
   '{postgres:{host:$host,port:5432,user:"unifi-core",database:"unifi-core",password:($pw|rtrimstr("\n"))}}' \
   > /data/unifi-core/config/overrides/local.json)
http=/usr/share/unifi-core/http
# Browsers and proxies may keep an error that carries no caching headers. One
# cached 404 for an app's main script hid Network after the script was back.
sed -i 's/^    internal;$/&\n    add_header Cache-Control "no-store" always;/' "$http/errors.conf"
grep -q no-store "$http/errors.conf"
if [[ -f /lab/ui.conf ]]; then
    install -m 0644 /lab/ui.conf /etc/nginx/network-ui.conf
    echo 'include /etc/nginx/network-ui.conf;' >> "$http/shared-server-defaults.conf"
fi
# Only a console that finished setup offers the Access sign-in.
if [[ -f /lab/access.conf ]]; then
    install -m 0644 /lab/access.conf /etc/nginx/access-login.conf
    install -m 0644 /lab/access.html /etc/nginx/access-login.html
    echo 'include /etc/nginx/access-login.conf;' >> "$http/shared-post-setup-server.conf"
fi
dbus-daemon --system --fork --nopidfile
nginx -c /etc/nginx/nginx.conf
./hooks/pre-start >/tmp/core-hook.log 2>&1
nginx -t
exec python3 -u /lab/manager.py
