#!/bin/bash
set -euo pipefail
mongo --ssl --sslCAFile /tls/ca.crt --sslPEMKeyFile /tls/identity.pem \
    localhost:27117/ace --quiet --eval 'db.runCommand({ping:1}).ok' | grep -qx 1
