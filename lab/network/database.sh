#!/bin/bash
set -euo pipefail
source /etc/default/unifi
install -d -o unifi -g unifi -m 0750 \
    "$UNIFI_MONGODB_DATA_DIR" "$UNIFI_MONGODB_LOG_DIR" "$UNIFI_MONGODB_RUN_DIR"
install -d -m 0700 -o unifi -g unifi /run/mongo-tls
install -m 0400 -o unifi -g unifi /tls/{identity.pem,ca.crt} /run/mongo-tls/
exec setpriv --reuid=unifi --regid=unifi --init-groups /usr/bin/mongod \
    --bind_ip_all --port 27117 --sslMode requireSSL \
    --sslCAFile /run/mongo-tls/ca.crt --sslPEMKeyFile /run/mongo-tls/identity.pem \
    --dbpath "$UNIFI_MONGODB_DATA_DIR" \
    --unixSocketPrefix "$UNIFI_MONGODB_RUN_DIR" \
    --wiredTigerEngineConfigString="cache_size=$UNIFI_MONGODB_CACHE_LIMIT"
