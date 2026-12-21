#!/bin/bash
# Network 10 using the UOS profile and the original Core and broker integrations.
set -euo pipefail
cd /usr/lib/unifi
set -a
source /etc/default/unifi
set +a
# The locked image already has Java 25 and the data/run/logs symlinks.
# Prepare fresh directories without the helper's mount or recursive chown.
install -d -o unifi -g unifi -m 0750 /run/unifi /var/lib/unifi \
    "$UNIFI_DATA_DIR" "$UNIFI_RUN_DIR" "$UNIFI_LOG_DIR" /var/opt/unifi/tmp

# Network 11 stamps this file once it has copied the data into PostgreSQL.
# Network 10 would start on the stale pre-migration MongoDB instead.
if [[ -s "$UNIFI_DATA_DIR/db_migrator/version" ]]; then
    echo "Network 11 has moved this console's data to PostgreSQL. Keep network11.enabled, or run tools/network11.py rollback." >&2
    exit 1
fi

# Network uses the loopback end of a mutually authenticated Mongo connection.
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
[[ -f "$props" && ! -L "$props" ]]
# java.util.Properties escapes colons on save. Refuse alternate or duplicate
# destinations before Java can log an obsolete URI with embedded credentials.
awk -F= '
    BEGIN {
        expect["db.mongo.local"]="false"
        expect["db.mongo.uri"]="mongodb://127.0.0.1:27117/ace"
        expect["statdb.mongo.uri"]="mongodb://127.0.0.1:27117/ace_stat"
        expect["unifi.db.name"]="ace"
    }
    /^[[:space:]]*([#!]|$)/ {next}
    /\\$/ || $1 ~ /\\/ {bad=1}
    /^[[:space:]]*(db[.]mongo[.](local|uri)|statdb[.]mongo[.]uri|unifi[.]db[.]name)([[:space:]:=]|$)/ {
        gsub(/\\:/, ":", $2)
        if (NF != 2 || !($1 in expect) || $2 != expect[$1] || ++seen[$1] != 1) bad=1
    }
    END {
        for (key in expect) if (seen[key] != 1) bad=1
        exit bad
    }
' "$props" || { echo "Unrecognized Network database settings" >&2; exit 1; }
for attempt in {1..90}; do
    if curl -fs --max-time 2 http://127.0.0.1:11081/api/system | jq -e '.hardware.uuid' >/dev/null &&
        test -s /etc/rabbitmq/ssl/root.cert && (exec 3<>/dev/tcp/127.0.0.1/5672) 2>/dev/null &&
        mongo 127.0.0.1:27117/ace --quiet --eval 'db.runCommand("ping").ok' \
        2>/dev/null | grep -qx 1; then
        break
    fi
    if (( attempt == 90 )); then
        echo "Core, RabbitMQ or MongoDB did not become ready" >&2
        exit 1
    fi
    sleep 1
done

read -ra tuning <<< "$UNIFI_JVM_OPTS"
# The vendor uses sudo with an absolute path. Only this disposable Network
# container sees the replacement. The original image stays byte-for-byte intact.
install -m 0755 /lab/check-mongo.sh /usr/bin/systemctl
exec setpriv --reuid=unifi --regid=unifi --init-groups /usr/bin/java \
    -Dfile.encoding=UTF-8 -Djava.awt.headless=true -Dapple.awt.UIElement=true \
    -Dunifi.core.enabled="$UNIFI_CORE_ENABLED" \
    -Dunifi.mongodb.service.enabled=false \
    -Dunifi.rmq.enabled="$UNIFI_MQ_ENABLED" \
    -Dunifi.rmq.certificates="$UNIFI_MQ_CERTIFICATES_DIR" \
    -Dunifi.external_disk.inserted= -Dspring.profiles.active=unifi-os \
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
