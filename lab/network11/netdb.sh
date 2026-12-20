#!/bin/bash
# Network 11's own PostgreSQL, on the upstream postgres image. Each major
# version gets its own data directory. A retained cluster of another major
# refuses to start: upgrade it deliberately with pg_upgrade instead.
set -euo pipefail
cd /tmp
major=${PG_MAJOR:?Use the upstream postgres image}
bin=/usr/lib/postgresql/$major/bin
data=/pg/$major
password=$(cat /auth/password)
[[ $password =~ ^[a-f0-9]{64}$ ]] || { echo "Expected a hex Network database password" >&2; exit 1; }
install -d -m 2775 -o postgres -g postgres /run/postgresql
if [[ -e /pg/initialized && $(cat /pg/initialized) != "$major" ]]; then
    echo "Retained cluster is PostgreSQL $(cat /pg/initialized), image is $major" >&2
    exit 1
fi
if [[ ! -e /pg/initialized ]]; then
    [[ ! -e $data ]] || { echo "Partial cluster in $data. Inspect before retrying." >&2; exit 1; }
    install -d -m 0700 -o postgres -g postgres "$data"
    runuser -u postgres -- "$bin/initdb" -D "$data" --encoding=UTF8 --locale=C.UTF-8 \
        --auth-local=peer --auth-host=scram-sha-256 >/dev/null
    runuser -u postgres -- "$bin/pg_ctl" -w -D "$data" -o "-h '' -k /run/postgresql -p 55432" \
        -l /tmp/bootstrap.log start
    # The vendor grants CREATEDB. Here the database exists up front and the
    # role owns only that one.
    runuser -u postgres -- psql -Xp 55432 -v ON_ERROR_STOP=1 -v pw="$password" >/dev/null <<'SQL'
CREATE ROLE unifi_network_admin LOGIN PASSWORD :'pw';
CREATE DATABASE "unifi-network" OWNER unifi_network_admin;
SQL
    echo 'host postgres,unifi-network unifi_network_admin all scram-sha-256' >> "$data/pg_hba.conf"
    runuser -u postgres -- "$bin/pg_ctl" -w -D "$data" stop
    echo "$major" > /pg/initialized
fi
unset password
exec setpriv --reuid=postgres --regid=postgres --init-groups "$bin/postgres" \
    -D "$data" -h '*' -k /run/postgresql -p 5432
