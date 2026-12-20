"""Upgrade a restored console's PostgreSQL 14 cluster to 16 with pg_upgrade.

Only for a namespace created by `tools/checkpoint.py restore`. The old
cluster stays beside the new one as main14 for rollback. Prints table and
row counts before and after, never row contents.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import checkpoint  # noqa: E402
import talos  # noqa: E402

DATABASES = ("unifi-core", "ulp-go", "ulp-go-syslog")
COUNT = r"""
set -euo pipefail
for db in unifi-core ulp-go ulp-go-syslog; do
    for t in $(runuser -u postgres -- psql -XAt -d "$db" -c \
        "select quote_ident(table_name) from information_schema.tables where table_schema='public' and table_type='BASE TABLE' order by 1"); do
        echo "$db $t $(runuser -u postgres -- psql -XAt -d "$db" -c "select count(*) from public.$t")"
    done
done
runuser -u postgres -- psql -XAt -c 'show server_version'
"""
UPGRADE = r"""
set -euo pipefail
d=/state/postgres
test "$(cat $d/main/PG_VERSION)" = 14
test ! -e $d/main14 && test ! -e $d/main16
install -d -m 0700 -o postgres -g postgres $d/main16 /tmp/pgup
cd /tmp/pgup
runuser -u postgres -- /usr/lib/postgresql/16/bin/initdb -D $d/main16 \
    --encoding=UTF8 --locale=C.UTF-8 --auth-local=peer --auth-host=scram-sha-256 >/dev/null
cp -p $d/main/pg_hba.conf $d/main16/pg_hba.conf
up() {
    runuser -u postgres -- /usr/lib/postgresql/16/bin/pg_upgrade \
        -b /usr/lib/postgresql/14/bin -B /usr/lib/postgresql/16/bin \
        -d $d/main -D $d/main16 --socketdir=/tmp/pgup --copy "$@"
}
up --check
up
mv $d/main $d/main14
mv $d/main16 $d/main
cat $d/main/PG_VERSION
"""


ROLLBACK = r"""
set -euo pipefail
d=/state/postgres
test "$(cat $d/main/PG_VERSION)" = 16 && test "$(cat $d/main14/PG_VERSION)" = 14
test ! -e $d/main16-failed
mv $d/main $d/main16-failed
mv $d/main14 $d/main
cat $d/main/PG_VERSION
"""


def guard(ns):
    talos.target()
    labels = talos.get("namespace", ns)["metadata"].get("labels", {})
    talos.require(
        ns != talos.NS and "uos.example.org/restore-of" in labels,
        "Only a restored namespace may be upgraded",
    )


def counts(ns):
    out = checkpoint.executor(ns)("db", COUNT).splitlines()
    return out[:-1], out[-1]


def upgrade(ns, script=UPGRADE, expect="16"):
    db = checkpoint.statefulset(ns, "db")["spec"]["template"]["spec"]
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "pg16-upgrade", "namespace": ns},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "imagePullSecrets": [{"name": "uos-pull"}],
            "affinity": db["affinity"],
            "containers": [
                {
                    "name": "upgrade",
                    "image": db["containers"][0]["image"],
                    "command": ["sleep", "3600"],
                    "securityContext": {"allowPrivilegeEscalation": False},
                    "volumeMounts": [{"name": "state", "mountPath": "/state"}],
                }
            ],
            "volumes": [
                {
                    "name": "state",
                    "persistentVolumeClaim": {"claimName": "state-split-db-0"},
                }
            ],
        },
    }
    talos.kube("create", "-f", "-", obj=pod)
    try:
        talos.kube(
            "-n",
            ns,
            "wait",
            "--for=condition=Ready",
            "pod/pg16-upgrade",
            "--timeout=300s",
            timeout=320,
        )
        out = talos.kube(
            "-n",
            ns,
            "exec",
            "pg16-upgrade",
            "--",
            "/bin/bash",
            "-ec",
            script,
            timeout=900,
        )
        talos.require(out.splitlines()[-1] == expect, f"Expected a {expect} cluster")
    finally:
        talos.kube(
            "-n", ns, "delete", "pod", "pg16-upgrade", "--wait=true", timeout=140
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument(
        "--rollback", action="store_true", help="Put the retained 14 cluster back"
    )
    args = parser.parse_args()
    ns = args.namespace
    guard(ns)
    if args.rollback:
        checkpoint.stop(ns)
        try:
            upgrade(ns, ROLLBACK, "14")
        finally:
            checkpoint.start(ns)
        rows, version = counts(ns)
        print(
            json.dumps(
                {
                    "version": version,
                    "tables": len(rows),
                    "identity": checkpoint.identity(ns)["identity"][3][:12],
                }
            )
        )
        return
    before_rows, before_version = counts(ns)
    before = checkpoint.identity(ns)
    checkpoint.stop(ns)
    try:
        upgrade(ns)
    finally:
        checkpoint.start(ns)
    after_rows, after_version = counts(ns)
    after = checkpoint.identity(ns)
    checkpoint.executor(ns)(
        "db", "runuser -u postgres -- vacuumdb --all --analyze-in-stages --quiet"
    )
    talos.require(before_rows == after_rows, "Row counts changed")
    # The PostgreSQL system identifier changes with a new cluster.
    talos.require(
        before["identity"][:3] == after["identity"][:3]
        and before["identity"][3] != after["identity"][3],
        "Core, Network or broker identity changed",
    )
    print(
        json.dumps(
            {
                "before": before_version,
                "after": after_version,
                "tables": len(after_rows),
                "rows": sum(int(r.split()[-1]) for r in after_rows),
            }
        )
    )
    print("PASS PostgreSQL upgraded with identical row counts and console identity")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
