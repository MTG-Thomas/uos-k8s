#!/bin/bash
# Network 11 launcher. Opt-in through network11.enabled on a split layout. Like the console's own app updater, it installs Ubiquiti's
# packages into the running vendor image, from files on the Network claim,
# and then starts Java against its own PostgreSQL server.
set -euo pipefail
packages=/data/unifi-packages
want=11.1.65-38186-1
have=$(dpkg-query -W -f '${Version}' unifi)
if dpkg --compare-versions "$have" gt "$want"; then
    # A later vendor image bundles a newer Network. Never downgrade it.
    echo "The image bundles Network $have, newer than the pinned $want. Review the pin before starting." >&2
    exit 1
fi
if [[ $have != "$want" ]]; then
    cd "$packages"
    sha256sum -c --strict - <<'SUMS'
fd1dec8f0742710d02ade38e2d4a912332304c86923f1f4063540f464fb755a6  unifi-matter-controller-1.0.4.deb
33b57f459134cea86f0f5771aeed8ad4a791d828bd397239cbcec0c08100137d  unifi-11.1.65.deb
SUMS
    # The vendor dpkg hooks log through journald and policy-rc.d keeps the
    # maintainer scripts from starting services. Both are restored after.
    hooks=$(mktemp -d)
    mv /etc/dpkg/dpkg.cfg.d/015-ubnt-dpkg-status /etc/dpkg/dpkg.cfg.d/020-ubnt-dpkg-cache "$hooks/"
    printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
    chmod 0755 /usr/sbin/policy-rc.d
    echo 'unifi unifi/has_backup boolean true' | debconf-set-selections
    DEBIAN_FRONTEND=noninteractive dpkg -i unifi-matter-controller-1.0.4.deb unifi-11.1.65.deb >/dev/null
    rm -f /usr/sbin/policy-rc.d
    mv "$hooks"/* /etc/dpkg/dpkg.cfg.d/
    rmdir "$hooks"
    [[ $(dpkg-query -W -f '${Version}' unifi) == "$want" ]]
    cd /
fi

# Network runs pg_dump before each migration and for its own backups, and
# pg_dump refuses a server newer than itself. The vendor image has 14 and 16.
# postgres-client brings the database image's own version, and the image's
# pg_wrapper picks the newest one.
client=$(echo /postgres-client/*)
major=${client##*/}
[[ $major =~ ^[0-9]+$ ]] || { echo "Expected one PostgreSQL client, found: $client" >&2; exit 1; }
[[ -e /usr/lib/postgresql/$major ]] || ln -s "$client" "/usr/lib/postgresql/$major"
for tool in pg_dump pg_restore; do
    [[ $($tool --version) == *" (PostgreSQL) $major."* ]] || {
        echo "Expected $tool $major, found: $($tool --version)" >&2
        exit 1
    }
done

cd /usr/lib/unifi
set -a
source /etc/default/unifi
set +a
install -d -o unifi -g unifi -m 0750 /run/unifi /var/lib/unifi \
    "$UNIFI_DATA_DIR" "$UNIFI_RUN_DIR" "$UNIFI_LOG_DIR" /var/opt/unifi/tmp

# Network 11 reads the legacy MongoDB once, through the same loopback relay,
# and stamps db_migrator/version when the copy into PostgreSQL is complete.
props="$UNIFI_DATA_DIR/system.properties"
[[ -f "$props" && ! -L "$props" ]] || { echo "Expected the retained Network properties" >&2; exit 1; }
# Devices elsewhere can use an outside STUN relay: Network gives them its name
# and asks it over HTTP to reach a device. Network reads these keys only here.
sed -i -e '/^stun\./d' -e '$a\' "$props"
if [[ -n ${STUN_DEVICE_HOST:-} ]]; then
    printf '%s\n' stun.type=ubic "stun.ubic.device_host=$STUN_DEVICE_HOST" \
        "stun.ubic.host=$STUN_RELAY_HOST" "stun.ubic.port=$STUN_RELAY_PORT" >> "$props"
fi
migrated=false
[[ -s "$UNIFI_DATA_DIR/db_migrator/version" ]] && migrated=true

password=$(cat /auth/network/password)
[[ $password =~ ^[a-f0-9]{64}$ ]] || { echo "Expected a hex Network database password" >&2; exit 1; }

for attempt in {1..90}; do
    if curl -fs --max-time 2 http://127.0.0.1:11081/api/system | jq -e '.hardware.uuid' >/dev/null &&
        test -s /etc/rabbitmq/ssl/root.cert && (exec 3<>/dev/tcp/127.0.0.1/5672) 2>/dev/null &&
        (exec 3<>"/dev/tcp/$PGHOST/5432") 2>/dev/null &&
        { $migrated || mongo 127.0.0.1:27117/ace --quiet --eval 'db.runCommand("ping").ok' \
            2>/dev/null | grep -qx 1; }; then
        break
    fi
    if (( attempt == 90 )); then
        echo "Core, RabbitMQ, PostgreSQL or MongoDB did not become ready" >&2
        exit 1
    fi
    sleep 1
done

read -ra tuning <<< "$UNIFI_JVM_OPTS"
install -m 0755 /lab/systemctl.sh /usr/bin/systemctl
# The embedded migrator runs in its own Spring context and reads only the
# environment. The password never appears in the command line.
export UNIFI_POSTGRESQL_HOST=$PGHOST UNIFI_POSTGRESQL_PORT=5432 \
    UNIFI_POSTGRESQL_ADMIN_USER=unifi_network_admin
export UNIFI_POSTGRESQL_ADMIN_PASSWORD=$password
unset password
exec setpriv --reuid=unifi --regid=unifi --init-groups /usr/bin/java \
    -Dfile.encoding=UTF-8 -Djava.awt.headless=true -Dapple.awt.UIElement=true \
    -Dunifi.core.enabled="$UNIFI_CORE_ENABLED" \
    -Dunifi.mongodb.service.enabled=false \
    -Dunifi.rmq.enabled="$UNIFI_MQ_ENABLED" \
    -Dunifi.rmq.certificates="$UNIFI_MQ_CERTIFICATES_DIR" \
    -Dunifi.active.db.mode=postgresql \
    -Dunifi.postgresql.host="$PGHOST" -Dunifi.postgresql.port=5432 \
    -Dunifi.postgresql.admin.user=unifi_network_admin \
    -Dspring.profiles.active=unifi-os \
    "${tuning[@]}" \
    -XX:+ExitOnOutOfMemoryError -XX:+CrashOnOutOfMemoryError \
    -XX:ErrorFile=/usr/lib/unifi/logs/unifi_crash.log \
    -Xlog:gc:logs/gc.log:time:filecount=2,filesize=5M \
    --add-opens java.base/java.lang=ALL-UNNAMED \
    --add-opens java.base/java.time=ALL-UNNAMED \
    --add-opens java.base/sun.security.util=ALL-UNNAMED \
    --add-opens java.base/java.io=ALL-UNNAMED \
    --add-opens java.rmi/sun.rmi.transport=ALL-UNNAMED \
    -jar /usr/lib/unifi/lib/ace.jar
