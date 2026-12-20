#!/bin/bash
set -euo pipefail

# Only an empty claim may acquire a new identity. Never repair or overwrite a
# partially restored console implicitly. The whole seed becomes visible at once.
if [[ ! -d /state/console ]]; then
    if [[ -n $(find /state -mindepth 1 -maxdepth 1 ! -name lost+found -print -quit) ]]; then
        echo "Unrecognized or interrupted seed on claim. Inspect before recovery." >&2
        exit 1
    fi
    mkdir /state/.initial
    cd /state/.initial
    cp -a /data /srv /var/log /var/lib/mongodb /var/lib/rabbitmq .
    install -d -m 0755 persistent
    install -d -m 0750 -o unifi -g unifi unifi
    install -d -m 0750 -o rabbitmq -g rabbitmq ssl
    # Network 10 rejects a v4 console UUID when it reads Core's system API.
    python3 -c 'import uuid; print(uuid.uuid5(uuid.NAMESPACE_URL, uuid.uuid4().urn))' > data/uos_uuid
    tr -d '-' < /proc/sys/kernel/random/uuid > machine-id
    chmod 0444 machine-id
    mv -T /state/.initial /state/console
fi

cd /state/console
for path in data persistent log srv unifi mongodb rabbitmq ssl; do
    [[ -d "$path" && ! -L "$path" ]] || { echo "Invalid state directory $path" >&2; exit 1; }
done
[[ -f data/uos_uuid && ! -L data/uos_uuid && -f machine-id && ! -L machine-id ]]
grep -Eq '^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$' data/uos_uuid
grep -Eq '^[a-f0-9]{32}$' machine-id

# pg-cluster-setup can remove a partial cluster before recreating it. Refuse
# incomplete restores before handing the volume back to the vendor boot path.
for db in data/postgresql/14/{main,apps}; do
    [[ -e "$db" || -L "$db" ]] || continue
    if [[ -L "$db" || ! -f "$db/.configured" || ! -s "$db/data/PG_VERSION" ]]; then
        echo "Incomplete $db. Recover the claim from a consistent snapshot." >&2
        exit 1
    fi
    for config in pg_ctl.conf pg_ident.conf start.conf pg_hba.conf; do
        [[ -s "$db/conf/$config" ]] || { echo "Incomplete $db/conf/$config" >&2; exit 1; }
    done
done
