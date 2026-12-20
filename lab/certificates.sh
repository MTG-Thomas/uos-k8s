#!/bin/bash
# One isolated CA per lab. The CA key is discarded after issuing this pair.
set -euo pipefail
umask 077
# Leaf lifetime. The CA outlives its leaves by one day.
days=${CERT_DAYS:-90}
[[ $days =~ ^[1-9][0-9]{0,3}$ ]] || { echo 'CERT_DAYS must be 1-9999' >&2; exit 1; }
mkdir -p /tls/{server,client}
if [[ -s /tls/server/identity.pem && -s /tls/client/identity.pem ]]; then
    cmp /tls/{server,client}/ca.crt
    for peer in server client; do
        openssl verify -CAfile /tls/$peer/ca.crt /tls/$peer/identity.pem >/dev/null
    done
    exit 0
fi
if [[ -n $(find /tls/{server,client} -mindepth 1 -print -quit) ]]; then
    echo 'Incomplete lab certificates. Restore both peers together.' >&2
    exit 1
fi
work=$(mktemp -d)
trap 'rm -f "$work"/{ca.key,ca.crt,peer.key,peer.csr,peer.crt}; rmdir "$work"' EXIT
cd "$work"
openssl req -x509 -newkey rsa:2048 -nodes -days "$((days + 1))" -subj /CN=uos-direct-lab \
    -addext 'basicConstraints=critical,CA:true' -keyout ca.key -out ca.crt 2>/dev/null
issue() {
    local role=$1 cn=$2 serial=$3
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$cn" \
        -addext 'basicConstraints=critical,CA:false' \
        -addext "subjectAltName=DNS:$cn,DNS:localhost" \
        -keyout peer.key -out peer.csr 2>/dev/null
    openssl x509 -req -in peer.csr -CA ca.crt -CAkey ca.key -set_serial "$serial" \
        -days "$days" -copy_extensions copy -out peer.crt 2>/dev/null
    cp ca.crt "/tls/$role/"
    cat peer.crt peer.key > "/tls/$role/identity.pem"
}
issue server uos-mongo 1
issue client uos-network 2
