#!/bin/bash
# Network 11 in the systemd-free lab. Same shape as lab/network/network.sh,
# plus the PostgreSQL connection that replaces MongoDB in Network 11.
set -euo pipefail
cd /usr/lib/unifi
set -a
source /etc/default/unifi
set +a
install -d -o unifi -g unifi -m 0750 /run/unifi /var/lib/unifi \
    "$UNIFI_DATA_DIR" "$UNIFI_RUN_DIR" "$UNIFI_LOG_DIR" /var/opt/unifi/tmp

# The 10.6 properties stay as they are: Network 11 reads the legacy MongoDB
# once to migrate it, through the same loopback relay.
props="$UNIFI_DATA_DIR/system.properties"
if [[ ! -e "$props" && ! -L "$props" ]]; then
    cat > "$props" <<'PROPERTIES'

db.mongo.local=false
db.mongo.uri=mongodb://127.0.0.1:27117/ace
statdb.mongo.uri=mongodb://127.0.0.1:27117/ace_stat
unifi.db.name=ace
PROPERTIES
    chown unifi:unifi "$props"
fi

# The vendor helper creates unifi_network_admin with CREATEDB on a trust-auth
# local cluster. Here the role exists already, with a SCRAM password that
# reaches Java only through its environment.
password=$(cat /auth/network/password)
[[ $password =~ ^[a-f0-9]{64}$ ]] || { echo "Expected a hex lab password" >&2; exit 1; }

# After the migrator stamps its version file, MongoDB is no longer needed.
migrated=false
[[ -s "$UNIFI_DATA_DIR/db_migrator/version" ]] && migrated=true
mongo_ready() {
    $migrated || mongo 127.0.0.1:27117/ace --quiet --eval 'db.runCommand("ping").ok' \
        2>/dev/null | grep -qx 1
}
for attempt in {1..90}; do
    if curl -fs --max-time 2 http://127.0.0.1:11081/api/system | jq -e '.hardware.uuid' >/dev/null &&
        test -s /etc/rabbitmq/ssl/root.cert && (exec 3<>/dev/tcp/127.0.0.1/5672) 2>/dev/null &&
        (exec 3<>"/dev/tcp/$PGHOST/5432") 2>/dev/null && mongo_ready; then
        break
    fi
    if (( attempt == 90 )); then
        echo "Core, RabbitMQ, PostgreSQL or MongoDB did not become ready" >&2
        exit 1
    fi
    sleep 1
done

read -ra tuning <<< "$UNIFI_JVM_OPTS"
install -m 0755 /net11/systemctl.sh /usr/bin/systemctl
# The embedded migrator runs in its own Spring context and ignores -D values.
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
