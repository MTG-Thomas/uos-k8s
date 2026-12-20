#!/bin/bash
set -euo pipefail
# Keep CA and broker private keys in the broker. Network gets the trust root.
cd /var/lib/rabbitmq
chown rabbitmq:rabbitmq .
if [[ -d tls ]]; then
    mkdir -p /etc/rabbitmq/ssl
    cp -a tls/. /etc/rabbitmq/ssl/
fi
/sbin/uos-rabbitmq-gen-certs-wrapper > /tmp/certs.log 2>&1
if [[ ! -d tls ]]; then
    cp -a /etc/rabbitmq/ssl tls
fi
install -m 0644 /etc/rabbitmq/ssl/root.cert /trust/root.cert
export RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS="+S 2:2"
export HOME=/var/lib/rabbitmq
exec setpriv --reuid=rabbitmq --regid=rabbitmq --init-groups /usr/lib/rabbitmq/bin/rabbitmq-server
