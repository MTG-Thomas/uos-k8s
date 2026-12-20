"""Exercise the chart against the loaded vendor filesystem on an isolated Docker network."""

import json
from pathlib import Path
import subprocess

chart = Path(__file__).resolve().parents[1] / "charts/uos"
pin = json.loads((chart / "release.json").read_text())
image = "uosserver@" + pin["manifest"]
script = r"""
set -euo pipefail
bash -ec "$SEED"
cd /state/console
test "$(stat -c %U data/unifi/data)" = unifi
test "$(stat -c %U log/postgresql)" = postgres
test "$(stat -c %U rabbitmq)" = rabbitmq
ids=$(cat data/uos_uuid machine-id)
python3 -c 'import uuid; assert uuid.UUID(open("data/uos_uuid").read().strip()).version == 5'
touch data/unifi/data/proof
bash -ec "$SEED"
test "$ids" = "$(cat data/uos_uuid machine-id)"
test -f data/unifi/data/proof
echo "PASS first seed, ownership, retained identity and existing data"
mv data/uos_uuid data/test-uuid
if bash -ec "$SEED" 2>/dev/null; then exit 1; fi
test ! -e data/uos_uuid
mv data/test-uuid data/uos_uuid
mkdir -p data/postgresql/14/main
if bash -ec "$SEED" 2>/dev/null; then exit 1; fi
echo "PASS rejected missing UUID and partial PostgreSQL restore"

cd /
grep -Fq 'ExecStartPre=+/sbin/uos-rabbitmq-gen-certs-wrapper' \
  /etc/systemd/system/rabbitmq-server.service.d/50-uos-cert-init.conf
/sbin/uos-rabbitmq-gen-certs-wrapper >/dev/null 2>&1
openssl verify -CAfile /etc/rabbitmq/ssl/root.cert /etc/rabbitmq/ssl/server.cert
before=$(sha256sum /etc/rabbitmq/ssl/server.cert)
/sbin/uos-rabbitmq-gen-certs-wrapper >/dev/null 2>&1
test "$before" = "$(sha256sum /etc/rabbitmq/ssl/server.cert)"
echo "PASS RabbitMQ certificate generation and reuse"

# Start only the packaged database binaries on disposable data. Exercise
# persistence across process restarts independently of systemd.
source /etc/default/unifi
install -d -m 0750 -o unifi -g unifi "$UNIFI_MONGODB_DATA_DIR"
mongo_cmd() { runuser -u unifi -- mongo --quiet 127.0.0.1:27117/study --eval "$1"; }
for phase in write read; do
    runuser -u unifi -- mongod --fork --bind_ip 127.0.0.1 --port 27117 \
      --dbpath "$UNIFI_MONGODB_DATA_DIR" --logpath "$UNIFI_MONGODB_LOG_DIR/mongod.log" \
      --unixSocketPrefix "$UNIFI_MONGODB_RUN_DIR" --wiredTigerCacheSizeGB 0.25 >/dev/null
    if [[ $phase == write ]]; then
        mongo_cmd 'db.probe.insert({n:17})' >/dev/null
    fi
    test "$(mongo_cmd 'print(db.probe.findOne().n)')" = 17
    runuser -u unifi -- mongod --dbpath "$UNIFI_MONGODB_DATA_DIR" --shutdown >/dev/null
done
echo "PASS local MongoDB round trip and restart"

source /etc/default/postgresql/14-main
pg() { runuser -u postgres -- "/usr/lib/postgresql/$PG_VERSION/bin/$1" "${@:2}"; }
install -d -m 0700 -o postgres -g postgres "$DIR/data" /tmp/pg
pg initdb -D "$DIR/data" --auth-local=peer --auth-host=scram-sha-256 >/dev/null
for phase in write read; do
    pg pg_ctl -w -D "$DIR/data" -o "-h '' -k /tmp/pg -p $CLUSTER_PORT" -l /tmp/pg/run.log start >/dev/null
    if [[ $phase == write ]]; then
        pg psql -h /tmp/pg -p "$CLUSTER_PORT" -c 'create table probe as select 17 n' >/dev/null
    fi
    test "$(pg psql -h /tmp/pg -p "$CLUSTER_PORT" -Atc 'select n from probe')" = 17
    pg pg_ctl -w -D "$DIR/data" stop >/dev/null
done
echo "PASS PostgreSQL main round trip and restart"
"""
if __name__ == "__main__":
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--pull",
            "never",
            "--tmpfs",
            "/state",
            "--tmpfs",
            "/etc/rabbitmq/ssl",
            "--env",
            "SEED=" + (chart / "files/seed.sh").read_text(),
            "--entrypoint",
            "/bin/bash",
            image,
            "-ec",
            script,
        ]
    )
    raise SystemExit(result.returncode)
