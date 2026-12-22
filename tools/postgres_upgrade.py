"""Move Core and Identity from the vendor's PostgreSQL 14 to upstream PostgreSQL.

upgrade (default): with Network, Core and Identity stopped, dump the three
databases inside the running vendor pod into /pg/migrate with the exact row
count of every table. Then set the chart's database.image. On first start,
lab/postgres/db.sh restores the dumps into /pg/<major> and serves clients only
if every count matches. Identity starts through lab/postgres/identity.sh,
which patches the one xorm query PostgreSQL 15 and later reject. The tool then
compares the console identity and counts with the values before, restarts
Identity once more (its failing path runs on a start with existing tables) and
compares again.

/pg/main is never written after the dump. --rollback stops the applications,
marks the rollback and returns db to the vendor image on that copy. Changes
made after the upgrade stay in /pg/<major>; the next upgrade moves it, the
dumps and the mark into /pg/retired-<time>.

Take a checkpoint first. The upgrade is offline for a few minutes.
"""

import argparse
import json
import subprocess
import time

if __package__:
    from . import checkpoint, talos, talos_check
else:
    import checkpoint
    import talos
    import talos_check

RELEASE = checkpoint.RELEASE
APPS = (("network",), ("core", "identity"))
DATABASES = ("unifi-core", "ulp-go", "ulp-go-syslog")
COUNTS = (talos.ROOT / "lab/postgres/counts.sql").read_text(encoding="utf-8")
CHART = talos.ROOT / "lab"

# Runs as root in the vendor db container while it serves PostgreSQL 14.
DUMP = r"""
set -euo pipefail
cd /tmp
[[ -s /pg/main/PG_VERSION && -e /pg/initialized ]] || { echo "No vendor cluster" >&2; exit 1; }
need=$(runuser -u postgres -- psql -XAtq -c "select sum(pg_database_size(datname)) * 3 from pg_database")
avail=$(df --output=avail -B1 /pg | tail -n 1)
(( avail > need )) || { echo "Not enough space in the db claim for the dumps and the new cluster" >&2; exit 1; }
old=()
for path in /pg/[0-9]* /pg/migrate /pg/rollback; do
    if [[ -e $path ]]; then old+=("$path"); fi
done
if (( ${#old[@]} )); then
    retired=/pg/retired-$STAMP
    mkdir "$retired"
    mv -- "${old[@]}" "$retired/"
    echo "Moved ${old[*]} to $retired"
fi
install -d -m 0700 -o postgres -g postgres /pg/migrate
for db in $DATABASES; do
    runuser -u postgres -- pg_dump -Fc -d "$db" -f "/pg/migrate/$db.dump"
    runuser -u postgres -- psql -XAtq -v ON_ERROR_STOP=1 -d "$db" <<'SQL'
@COUNTS@
SQL
done > /pg/migrate/counts.partial
mv /pg/migrate/counts.partial /pg/migrate/counts
chown postgres:postgres /pg/migrate/counts
sync
wc -l < /pg/migrate/counts
"""

# Runs as root in the upstream db container.
STATUS = r"""
set -euo pipefail
test -e "/pg/$PG_MAJOR.initialized"
cmp -s /pg/migrate/counts /pg/migrate/restored
echo "$PG_MAJOR $(runuser -u postgres -- psql -XAtqc 'show server_version_num')"
"""


def helm(*args, out=False):
    proc = subprocess.run(
        ["helm", "--kube-context", talos.CONTEXT, *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE if out else subprocess.DEVNULL,
    )
    return proc.stdout


def deployed(ns):
    rows = json.loads(
        helm("-n", ns, "list", "--filter", f"^{RELEASE}$", "-o", "json", out=True)
    )
    talos.require(
        len(rows) == 1 and rows[0]["status"] == "deployed", "Release is not deployed"
    )
    return rows[0]


def chart_version():
    for line in (CHART / "Chart.yaml").read_text(encoding="utf-8").splitlines():
        if line.startswith("version:"):
            return line.split(":", 1)[1].strip()
    raise RuntimeError("Chart has no version")


def same_version(chart):
    # Flux appends the source revision to the version: 0.8.3+a5527ef.
    return chart.split("+")[0] == f"uos-direct-{chart_version()}"


def db_image(ns):
    return checkpoint.statefulset(ns, "db")["spec"]["template"]["spec"]["containers"][
        0
    ]["image"]


def run(ns, role, script, env=None):
    """Run a script on stdin in a role's container; return its output."""
    prefix = "".join(f"export {k}={v!r}\n" for k, v in (env or {}).items())
    return subprocess.run(
        [
            *talos.K,
            "-n",
            ns,
            "exec",
            "-i",
            f"{RELEASE}-{role}-0",
            "-c",
            role,
            "--",
            "/bin/bash",
            "-s",
        ],
        # Bytes: a text-mode pipe on Windows would send CRLF to bash.
        input=(prefix + script).encode(),
        stdout=subprocess.PIPE,
        check=True,
        timeout=900,
    ).stdout.decode().strip()


def stop_apps(ns):
    for group in APPS:
        for role in group:
            checkpoint.scale(ns, role, 0)
        for role in group:
            checkpoint.kube(
                "-n",
                ns,
                "wait",
                "--for=delete",
                f"pod/{RELEASE}-{role}-0",
                "--timeout=300s",
                timeout=320,
            )
        print("stopped", ",".join(group), flush=True)


def set_image(ns, image):
    helm(
        "-n",
        ns,
        "upgrade",
        RELEASE,
        str(CHART),
        "--reuse-values",
        "--set-string",
        f"database.image={image}",
        "--wait",
        "--timeout",
        "20m",
    )
    # Scale anything still stopped and wait for every role, consumers last.
    checkpoint.start(ns)


def same_console(before, after):
    # The PostgreSQL system identifier changes with the new cluster.
    talos.require(
        before["identity"][:3] == after["identity"][:3]
        and {k: before[k] for k in ("sites", "devices", "admins")}
        == {k: after[k] for k in ("sites", "devices", "admins")},
        "Console identity or counts changed",
    )


def restart_identity(ns):
    checkpoint.kube("-n", ns, "delete", "pod", f"{RELEASE}-identity-0", timeout=120)
    checkpoint.kube(
        "-n",
        ns,
        "rollout",
        "status",
        f"statefulset/{RELEASE}-identity",
        "--timeout=600s",
        timeout=620,
    )


def upgrade(ns, image):
    talos.target()
    talos.helm_allowed(ns)
    release = deployed(ns)
    talos.require(
        same_version(release["chart"]),
        "Upgrade the release to this chart first, with its usual values",
    )
    talos.require(
        db_image(ns) == talos_check.REPO + "@" + talos_check.check.PIN["manifest"],
        "db does not run the vendor image",
    )
    before = checkpoint.identity(ns)
    started = time.monotonic()
    stop_apps(ns)
    tables = run(
        ns,
        "db",
        DUMP.replace("@COUNTS@", COUNTS.strip()),
        {
            "STAMP": checkpoint.now().strftime("%Y%m%dT%H%M%SZ"),
            "DATABASES": " ".join(DATABASES),
        },
    )
    print("dumped", DATABASES, "with", tables.splitlines()[-1], "tables", flush=True)
    set_image(ns, image)
    major, version = run(ns, "db", STATUS).split()
    talos.require(
        version.startswith(major) and int(version) >= 150000,
        "Unexpected PostgreSQL version",
    )
    print("db serves PostgreSQL", version, "with matching row counts", flush=True)
    after = checkpoint.identity(ns)
    same_console(before, after)
    restart_identity(ns)
    same_console(before, checkpoint.identity(ns))
    print(
        f"PASS PostgreSQL {major} for Core and Identity in {ns} after "
        f"{round(time.monotonic() - started)} s; previous Helm revision {release['revision']}",
        flush=True,
    )


def rollback(ns):
    talos.target()
    talos.helm_allowed(ns)
    deployed(ns)
    talos.require(
        db_image(ns) != talos_check.REPO + "@" + talos_check.check.PIN["manifest"],
        "db already runs the vendor image",
    )
    before = checkpoint.identity(ns)
    stop_apps(ns)
    run(ns, "db", "set -euo pipefail\ntouch /pg/rollback\nsync\n")
    set_image(ns, "")
    version = run(
        ns, "db", "runuser -u postgres -- psql -XAtqc 'show server_version_num'"
    )
    talos.require(version.startswith("14"), "Expected the vendor PostgreSQL 14")
    same_console(before, checkpoint.identity(ns))
    print(
        f"PASS rolled back {ns} to the vendor PostgreSQL {version}. "
        "Changes since the upgrade remain in /pg/<major>.",
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", default=talos.NS)
    parser.add_argument(
        "--image",
        default=talos_check.POSTGRES,
        help="Upstream postgres image by digest.",
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="Return db to the vendor image and the pre-upgrade cluster.",
    )
    args = parser.parse_args()
    talos.require(
        args.image == talos_check.POSTGRES,
        "Use the reviewed image in talos_check.POSTGRES",
    )
    if args.rollback:
        rollback(args.namespace)
    else:
        upgrade(args.namespace, args.image)


if __name__ == "__main__":
    main()
