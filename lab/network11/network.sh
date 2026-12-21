#!/bin/bash
# Network 11 launcher. Opt-in through network11.enabled on a split layout. Like the console's own app updater, it installs Ubiquiti's
# packages into the running vendor image, from files on the Network claim,
# and then starts Java against its own PostgreSQL server.
set -euo pipefail
packages=/data/unifi-packages
want=11.1.61-38169-1
have=$(dpkg-query -W -f '${Version}' unifi)
if dpkg --compare-versions "$have" gt "$want"; then
    # A later vendor image bundles a newer Network. Never downgrade it.
    echo "The image bundles Network $have, newer than the pinned $want. Review the pin before starting." >&2
    exit 1
fi
if [[ $have != "$want" ]]; then
    cd "$packages"
    sha256sum -c --strict - <<'SUMS'
e13e0ec75340a0bcb56b900c55663382411915c57a89449677a1e1eb11b19186  unifi-matter-controller-1.0.3.deb
3f83b641128fac9f8ef7516ad2d42cb7d329a5b88ce7cba7689bb0fd733ba1c2  unifi-11.1.61.deb
SUMS
    # The vendor dpkg hooks log through journald and policy-rc.d keeps the
    # maintainer scripts from starting services. Both are restored after.
    hooks=$(mktemp -d)
    mv /etc/dpkg/dpkg.cfg.d/015-ubnt-dpkg-status /etc/dpkg/dpkg.cfg.d/020-ubnt-dpkg-cache "$hooks/"
    printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
    chmod 0755 /usr/sbin/policy-rc.d
    echo 'unifi unifi/has_backup boolean true' | debconf-set-selections
    DEBIAN_FRONTEND=noninteractive dpkg -i unifi-matter-controller-1.0.3.deb unifi-11.1.61.deb >/dev/null
    rm -f /usr/sbin/policy-rc.d
    mv "$hooks"/* /etc/dpkg/dpkg.cfg.d/
    rmdir "$hooks"
    [[ $(dpkg-query -W -f '${Version}' unifi) == "$want" ]]
    cd /
fi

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
