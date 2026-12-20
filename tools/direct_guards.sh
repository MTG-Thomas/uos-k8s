#!/bin/bash
# Run only in direct.py's fresh, disconnected container with disposable state.
set -euo pipefail
[[ -r /lab/db.sh && ! -e /pg/initialized && ! -e /pg/main &&
   ! -e /data/unifi/data/system.properties && ! -e /data/unifi-core ]]
grep -qE ' /pg tmpfs ' /proc/mounts
grep -qE ' /auth tmpfs ' /proc/mounts
for f in /lab/*.sh /lab/*/*.sh; do bash -n "$f"; done
echo 'PASS launcher syntax'
mkdir -p /auth/{core,ulp} /pg /data/unifi-core /run/mongo-tls
touch /pg/initialized
if timeout 10 bash /lab/db.sh >/dev/null 2>&1; then exit 1; fi
test ! -e /pg/main; echo 'PASS missing database with retained marker rejected'
rm /pg/initialized
touch /data/unifi-core/.initialized
if bash /lab/core/start.sh >/dev/null 2>&1; then exit 1; fi
test ! -e /data/uos_uuid; echo 'PASS missing UUID with retained marker rejected'
if bash /lab/network/check-mongo.sh stop mongod >/dev/null 2>&1; then exit 1; fi
if bash /lab/network/check-mongo.sh start mongod >/dev/null 2>&1; then exit 1; fi
echo 'PASS unsupported stop and absent database rejected'
props=/data/unifi/data/system.properties
printf '%s\n' db.mongo.local=false db.mongo.uri=mongodb://remote:27117/ace statdb.mongo.uri=mongodb://127.0.0.1:27117/ace_stat unifi.db.name=ace >"$props"
if timeout 3 bash /lab/network/network.sh >/tmp/results 2>&1; then exit 1;fi
grep -q 'Unrecognized Network database settings' /tmp/results
echo 'PASS non-local Mongo configuration rejected'
sed -i 's/remote/127.0.0.1/g' "$props"
echo 'db.mongo.uri=mongodb://127.0.0.1:27117/ace' >> "$props"
if timeout 3 bash /lab/network/network.sh >/tmp/results 2>&1; then exit 1;fi
grep -q 'Unrecognized Network database settings' /tmp/results
echo 'PASS duplicate Mongo configuration rejected'
mkdir /tls
chown unifi:unifi /tls
for i in 1 2;do setpriv --reuid=unifi --regid=unifi --init-groups bash /lab/certificates.sh;done
echo 'PASS certificate generation and reuse under non-root account'

(umask 077; openssl rand -hex 32 > /auth/core/password; cp /auth/core/password /auth/ulp/password)
export AUTH_MODE=mounted
if timeout 10 bash /lab/db.sh 2>/dev/null; then exit 1;fi
echo 'PASS rejected duplicate credential'
openssl rand -hex 32 >/auth/ulp/password
bash /lab/db.sh >/tmp/startlog 2>&1 &
pid=$!
for i in {1..25}; do if pg_isready -q -p 5432; then break;fi; sleep 1;done
runuser -u postgres -- psql -XAtc "SELECT count(*) FROM pg_database WHERE datname IN ('unifi-core','ulp-go','ulp-go-syslog')" | grep -qx 3
for role in core ulp;do
    db=unifi-core; if [[ $role == ulp ]]; then db=ulp-go;fi
    PGPASSWORD=$(cat /auth/$role/password) psql -XAtq -U "$db" -h 127.0.0.1 -d "$db" -c 'select 1' | grep -qx 1
done
echo "PASS mounted PostgreSQL credentials"
kill -TERM "$pid"; wait "$pid"
