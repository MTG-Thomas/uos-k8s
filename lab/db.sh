#!/bin/bash
# Disposable lab only. Never attach an existing console's database.
set -euo pipefail
cd /tmp
# New clusters use 14, the version the vendor configures. Retained data keeps
# the major version written in its PG_VERSION, so an upgraded cluster selects 16.
version=14
[[ -s /pg/main/PG_VERSION ]] && version=$(cat /pg/main/PG_VERSION)
[[ $version =~ ^(14|16)$ ]] || { echo "Unsupported PostgreSQL data version" >&2; exit 1; }
bin=/usr/lib/postgresql/$version/bin
# After tools/postgres_upgrade.py the live data is in /pg/<major> on the
# upstream image, and /pg/main is the stale pre-upgrade copy. Serve it again
# only after `postgres_upgrade.py --rollback` has marked the rollback.
for marker in /pg/[0-9]*.initialized; do
    [[ -e $marker && ! -e /pg/rollback ]] || continue
    echo "${marker%.initialized} holds the live data. Keep database.image, or run tools/postgres_upgrade.py --rollback." >&2
    exit 1
done
clients=samenet
if [[ ${AUTH_MODE:-generate} == mounted ]]; then
    # Pods can live on different subnets. The chart also restricts the source
    # to this release's application pod via a mandatory NetworkPolicy.
    clients=all
    for file in /auth/{core,ulp}/password; do
        [[ $(cat "$file") =~ ^[a-f0-9]{64}$ ]] || { echo "Expected a hex lab password" >&2; exit 1; }
    done
    [[ $(cat /auth/core/password) != "$(cat /auth/ulp/password)" ]] || { echo "Use unique passwords" >&2; exit 1; }
fi
install -d -m 2775 -o postgres -g postgres /run/postgresql
if [[ ! -e /pg/main ]]; then
    if [[ -e /pg/initialized || -L /pg/main ]] ||
       [[ $clients == samenet && ( -e /auth/core/password || -e /auth/ulp/password ) ]]; then
        echo "Missing database with retained state. Restore matching volumes." >&2
        exit 1
    fi
    install -d -m 0700 -o postgres -g postgres /pg/main
    runuser -u postgres -- "$bin/initdb" -D /pg/main --encoding=UTF8 --locale=C.UTF-8 --auth-local=peer --auth-host=scram-sha-256 >/dev/null
    runuser -u postgres -- "$bin/pg_ctl" -w -D /pg/main -o "-h '' -k /run/postgresql -p 55432" -l /tmp/bootstrap.log start
    provision() {
        local role=$1 directory=$2
        if [[ ${AUTH_MODE:-generate} == generate ]]; then
            (umask 077; openssl rand -hex 32 > "$directory/password")
        fi
        runuser -u postgres -- psql -Xp 55432 -v ON_ERROR_STOP=1 <<SQL
CREATE ROLE "$role" LOGIN PASSWORD '$(cat "$directory/password")';
CREATE DATABASE "$role" OWNER "$role";
SQL
        echo "host $role $role $clients scram-sha-256" >> /pg/main/pg_hba.conf
    }
    provision unifi-core /auth/core
    provision ulp-go /auth/ulp
    runuser -u postgres -- createdb -p 55432 -O ulp-go ulp-go-syslog
    echo "host ulp-go-syslog ulp-go $clients scram-sha-256" >> /pg/main/pg_hba.conf
    runuser -u postgres -- "$bin/pg_ctl" -w -D /pg/main stop
    touch /pg/initialized
fi
test -f /pg/initialized && test -s /auth/core/password && test -s /auth/ulp/password || exit 1
exec setpriv --reuid=postgres --regid=postgres --init-groups "$bin/postgres" -D /pg/main -h '*' -k /run/postgresql -p 5432
