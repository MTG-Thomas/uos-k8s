#!/bin/bash
# Run offline with an empty tmpfs. Only the Kubernetes Secret goes to stdout.
set -euo pipefail
umask 077
# RENEW=1 issues certificates only. It never creates or prints database passwords.
days=${CERT_DAYS:-90}
[[ $days =~ ^[1-9][0-9]{0,3}$ ]] || { echo 'CERT_DAYS must be 1-9999' >&2; exit 1; }
bash /lab/certificates.sh
cd /tls
if [[ ${RENEW:-0} != 1 ]]; then
    openssl rand -hex 32 > core
    openssl rand -hex 32 > ulp
fi
# Separate issuer so no bridge credential can authorize a MongoDB client.
openssl req -x509 -newkey rsa:2048 -nodes -days "$((days + 1))" -subj /CN=uos-split \
    -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -addext 'basicConstraints=critical,CA:true' -keyout bridge.key -out bridge.crt 2>/dev/null
serial=0
for role in core identity network rabbit tunnel; do
    openssl req -newkey rsa:2048 -nodes -subj "/CN=$role.uos" \
        -addext 'keyUsage=critical,digitalSignature,keyEncipherment' \
        -addext 'extendedKeyUsage=serverAuth,clientAuth' \
        -addext 'basicConstraints=critical,CA:false' -addext "subjectAltName=DNS:$role.uos" \
        -keyout peer.key -out peer.csr 2>/dev/null
    openssl x509 -req -in peer.csr -CA bridge.crt -CAkey bridge.key -set_serial "$((++serial))" \
        -days "$days" -copy_extensions copy -out peer.crt 2>/dev/null
    cat peer.crt peer.key > "$role.pem"
    openssl verify -x509_strict -CAfile bridge.crt -verify_hostname "$role.uos" \
        -purpose sslserver peer.crt >/dev/null
    openssl verify -x509_strict -CAfile bridge.crt -purpose sslclient peer.crt >/dev/null
done
python3 - <<'PY'
import json
from pathlib import Path
import os
names = ["bridge.crt", "core.pem", "identity.pem", "network.pem", "rabbit.pem", "tunnel.pem"]
if os.environ.get("RENEW") != "1":
    names = ["core", "ulp", *names]
files = {name: name for name in names}
files.update({"ca.crt": "server/ca.crt", "server.pem": "server/identity.pem",
              "client.pem": "client/identity.pem"})
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "uos-auth"},
                  "type": "Opaque", "stringData": {k: Path(v).read_text() for k, v in files.items()}}))
PY
