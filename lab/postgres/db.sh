#!/bin/bash
# Core and Identity's PostgreSQL on the upstream postgres image, selected by
# database.image. The cluster lives in /pg/<major>. The vendor 14 cluster in
# /pg/main is never opened here, so rolling the chart back returns to it.
# On first start, dumps left in /pg/migrate by tools/postgres_upgrade.py are
# restored into the new cluster before it accepts connections.
set -euo pipefail
cd /tmp
major=${PG_MAJOR:?Use the upstream postgres image}
bin=/usr/lib/postgresql/$major/bin
data=/pg/$major
for file in /auth/{core,ulp}/password; do
    [[ $(cat "$file") =~ ^[a-f0-9]{64}$ ]] || { echo "Expected a hex lab password" >&2; exit 1; }
done
[[ $(cat /auth/core/password) != "$(cat /auth/ulp/password)" ]] || { echo "Use unique passwords" >&2; exit 1; }
# After a rollback the vendor cluster in /pg/main holds the live data again.
if [[ -e /pg/rollback ]]; then
    echo "Rolled back to /pg/main. Upgrade again with tools/postgres_upgrade.py." >&2
    exit 1
fi
install -d -m 2775 -o postgres -g postgres /run/postgresql
if [[ ! -e /pg/$major.initialized ]]; then
    # Without the marker the cluster never served a client: an earlier
    # bootstrap stopped partway. Start it again from the dumps.
    if [[ -e $data ]]; then
        echo "Discarding the unfinished bootstrap in $data"
        rm -rf -- "$data"
    fi
    if [[ -e /pg/main && ! -s /pg/migrate/counts ]]; then
        echo "Retained vendor cluster without dumps. Run tools/postgres_upgrade.py." >&2
        exit 1
    fi
    install -d -m 0700 -o postgres -g postgres "$data"
    runuser -u postgres -- "$bin/initdb" -D "$data" --encoding=UTF8 --locale=C.UTF-8 \
        --auth-local=peer --auth-host=scram-sha-256 >/dev/null
    runuser -u postgres -- "$bin/pg_ctl" -w -D "$data" -o "-h '' -k /run/postgresql -p 55432" \
        -l /tmp/bootstrap.log start
    sql() { runuser -u postgres -- psql -Xqp 55432 -v ON_ERROR_STOP=1 "$@"; }
    # Same roles, passwords and databases as lab/db.sh provisions.
    sql -v pw="$(cat /auth/core/password)" <<'SQL'
CREATE ROLE "unifi-core" LOGIN PASSWORD :'pw';
CREATE DATABASE "unifi-core" OWNER "unifi-core";
SQL
    sql -v pw="$(cat /auth/ulp/password)" <<'SQL'
CREATE ROLE "ulp-go" LOGIN PASSWORD :'pw';
CREATE DATABASE "ulp-go" OWNER "ulp-go";
CREATE DATABASE "ulp-go-syslog" OWNER "ulp-go";
SQL
    cat >> "$data/pg_hba.conf" <<'HBA'
host unifi-core unifi-core all scram-sha-256
host ulp-go ulp-go all scram-sha-256
host ulp-go-syslog ulp-go all scram-sha-256
HBA
    if [[ -s /pg/migrate/counts ]]; then
        # The vendor image's postgres is uid 100; this image's is 999.
        chown -R postgres:postgres /pg/migrate
        for pair in unifi-core:unifi-core ulp-go:ulp-go ulp-go-syslog:ulp-go; do
            db=${pair%%:*} owner=${pair##*:}
            test -s "/pg/migrate/$db.dump"
            runuser -u postgres -- "$bin/pg_restore" -p 55432 -h /run/postgresql --exit-on-error \
                --no-owner --role="$owner" -d "$db" "/pg/migrate/$db.dump"
            runuser -u postgres -- "$bin/vacuumdb" -p 55432 -h /run/postgresql -q --analyze-only -d "$db"
        done
        # Nothing has connected yet, so every table must match the source.
        for db in unifi-core ulp-go ulp-go-syslog; do
            runuser -u postgres -- psql -XAtq -p 55432 -v ON_ERROR_STOP=1 -d "$db" -f /lab/postgres/counts.sql
        done > /pg/migrate/restored
        if ! cmp -s /pg/migrate/counts /pg/migrate/restored; then
            echo "Restored row counts differ from the source. Not serving." >&2
            exit 1
        fi
        echo "Restored Core and Identity from /pg/migrate: $(wc -l < /pg/migrate/counts) tables match"
    fi
    runuser -u postgres -- "$bin/pg_ctl" -w -D "$data" stop
    echo "$major" > "/pg/$major.initialized"
fi
# With chart mode directory, unifi-directory's own role and database. Kept in
# step with the Secret on every start. Turning the mode off leaves them unused.
if [[ -e /auth/directory/password ]]; then
    directory=$(cat /auth/directory/password)
    [[ $directory =~ ^[a-f0-9]{64}$ ]] || { echo "Expected a hex lab password" >&2; exit 1; }
    for file in /auth/{core,ulp}/password; do
        [[ $directory != "$(cat "$file")" ]] || { echo "Use unique passwords" >&2; exit 1; }
    done
    runuser -u postgres -- "$bin/pg_ctl" -w -D "$data" -o "-h '' -k /run/postgresql -p 55432" \
        -l /tmp/directory.log start
    runuser -u postgres -- psql -Xqp 55432 -v ON_ERROR_STOP=1 -v pw="$directory" <<'SQL'
SELECT 'CREATE ROLE "unifi-directory" LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'unifi-directory')\gexec
ALTER ROLE "unifi-directory" LOGIN PASSWORD :'pw';
SELECT 'CREATE DATABASE "unifi-directory" OWNER "unifi-directory"'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'unifi-directory')\gexec
SQL
    unset directory
    line='host unifi-directory unifi-directory all scram-sha-256'
    grep -qxF "$line" "$data/pg_hba.conf" || echo "$line" >> "$data/pg_hba.conf"
    runuser -u postgres -- "$bin/pg_ctl" -w -D "$data" stop
fi
exec setpriv --reuid=postgres --regid=postgres --init-groups "$bin/postgres" \
    -D "$data" -h '*' -k /run/postgresql -p 5432
