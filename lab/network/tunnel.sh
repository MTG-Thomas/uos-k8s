#!/bin/bash
# Preserve localhost for Network. Only this sidecar gets the client identity.
set -euo pipefail
[[ $MONGO_HOST =~ ^[a-z0-9.-]+$ ]]
install -d -m 0700 -o unifi -g unifi /run/mongo-tls
install -m 0400 -o unifi -g unifi /tls/{identity.pem,ca.crt} /run/mongo-tls/
cd /run/mongo-tls
exec setpriv --reuid=unifi --regid=unifi --init-groups socat \
    TCP4-LISTEN:27117,bind=127.0.0.1,reuseaddr,fork \
    "OPENSSL:$MONGO_HOST:27117,verify=1,commonname=uos-mongo,cafile=ca.crt,cert=identity.pem"
