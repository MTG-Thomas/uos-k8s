"""Move the split console's Network from 10 on MongoDB to 11 on its own PostgreSQL.

baseline  record identity, the Network version and per-collection MongoDB counts
prepare   add a `network` password to the credentials Secret and copy the two
          hash-pinned packages onto the Network claim
upgrade   given a checkpoint of this namespace that still matches it, enable
          chart mode network11 and wait for Network 11 with the same identity
compare   compare identity and MongoDB counts with PostgreSQL after the move
rollback  write that checkpoint back over every claim, set Network 11's
          database aside and turn the mode off

Network 11's migration is one-way. The checkpoint taken just before is the
way back, and rollback loses every change made after it. Rehearse on a
namespace created by `tools/checkpoint.py restore` first. Prints counts and
hashes, never row contents or credentials.
"""

import argparse
import base64
import datetime as dt
import io
import json
import secrets
import subprocess
import sys
import tarfile
import time
from pathlib import Path

if __package__:
    from . import checkpoint, postgres_upgrade, talos, talos_check, vault
else:
    import checkpoint
    import postgres_upgrade
    import talos
    import talos_check
    import vault

PACKAGES = {
    "unifi-matter-controller-1.0.3.deb": "e13e0ec75340a0bcb56b900c55663382411915c57a89449677a1e1eb11b19186",
    "unifi-11.1.61.deb": "3f83b641128fac9f8ef7516ad2d42cb7d329a5b88ce7cba7689bb0fd733ba1c2",
}
RELEASE = checkpoint.RELEASE
SECRET = "uos-auth"
# The checkpoint must be this recent and still match the console.
FRESH = dt.timedelta(hours=6)

MONGO_COUNTS = r"""
mongo 127.0.0.1:27117/ace --quiet --eval '
var o = {};
db.getCollectionNames().forEach(function (c) { o[c] = db[c].count(); });
print(JSON.stringify(o));'
"""
PG_COUNTS = r"""
runuser -u postgres -- psql -XAt -d unifi-network -c "
select json_object_agg(table_schema || '.' || table_name,
  (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]::text::bigint)
from information_schema.tables
where table_type = 'BASE TABLE' and table_schema not in ('pg_catalog', 'information_schema')"
runuser -u postgres -- psql -XAt -c "show server_version"
"""
STATUS = "curl -fsS --max-time 5 http://127.0.0.1:8081/status"
MIGRATION_LOG = (
    "grep -hE 'Phase 1 execution summary|version file stamped|Phase 0 migration|"
    "failed|FAILED|Migration decision' /data/unifi/logs/migration.log | cut -c1-240 | tail -20"
)
# Moves Network 11's cluster aside on its claim, mounted whole at /state.
# netdb.sh then initializes an empty one on the next enable.
SET_ASIDE = r"""
set -eu
cd /state/postgres
retired=retired-$STAMP
mkdir "$retired"
for path in * .[!.]*; do
    case $path in retired-*|'*'|'.[!.]*') ;; *) mv -- "$path" "$retired/" ;; esac
done
sync
ls "$retired"
"""


def execute(ns):
    return checkpoint.executor(ns)


def values(ns):
    return json.loads(
        postgres_upgrade.helm("-n", ns, "get", "values", RELEASE, "-o", "json", out=True)
    )


def enabled(ns):
    return bool((values(ns).get("network11") or {}).get("enabled"))


def same_chart(ns):
    release = postgres_upgrade.deployed(ns)
    talos.require(
        postgres_upgrade.same_version(release["chart"]),
        "Upgrade the release to this chart first, with its usual values",
    )
    return release


def network_status(ns):
    return json.loads(execute(ns)("network", STATUS))["meta"]


def fingerprints(ns):
    return checkpoint.identity(ns, attempts=10)["identity"]


def baseline(ns, out):
    talos.target()
    talos.require(not enabled(ns), "Network 11 is already enabled")
    record = {
        "identity": fingerprints(ns),
        "mongo": json.loads(execute(ns)("tunnel", MONGO_COUNTS)),
        "status": network_status(ns)["server_version"],
    }
    out.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    nonzero = {k: v for k, v in record["mongo"].items() if v}
    print(f"PASS baseline Network {record['status']}, {len(nonzero)} non-empty collections", flush=True)


def packages_on_claim(ns):
    sums = execute(ns)(
        "network", "cd /data/unifi-packages 2>/dev/null && sha256sum " + " ".join(PACKAGES) + " || true"
    )
    return {line.split()[1]: line.split()[0] for line in sums.splitlines() if line.strip()}


def has_password(ns):
    return "network" in talos.get("secret", "-n", ns, SECRET)["data"]


def prepare(ns, packages):
    talos.target()
    for name, digest in PACKAGES.items():
        talos.require(checkpoint.sha256(packages / name) == digest, f"{name} hash mismatch")
    secret = talos.get("secret", "-n", ns, SECRET)
    if "network" not in secret["data"]:
        talos.require(not vault.owner(secret), "Add the network key to the vault instead")
        # Generated here and sent on stdin. Never printed or written to disk.
        # The replace carries the resourceVersion, so a concurrent change fails.
        secret["data"]["network"] = base64.b64encode(secrets.token_hex(32).encode()).decode()
        subprocess.run(
            [*talos.K, "-n", ns, "replace", "-f", "-"],
            input=json.dumps(secret).encode(), stdout=subprocess.DEVNULL, check=True,
        )
        print("added a network database password to", SECRET, flush=True)
    del secret
    if packages_on_claim(ns) != PACKAGES:
        need = sum((packages / name).stat().st_size for name in PACKAGES)
        free = int(execute(ns)("network", "df --output=avail -B1 /data | tail -n 1").strip())
        talos.require(free > need + (200 << 20), "Not enough space on the Network claim")
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name in PACKAGES:
                info = tar.gettarinfo(str(packages / name), arcname=name)
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                info.mode = 0o644
                with open(packages / name, "rb") as f:
                    tar.addfile(info, f)
        subprocess.run(
            [*talos.K, "-n", ns, "exec", "-i", f"{RELEASE}-network-0", "-c", "network", "--",
             "/bin/bash", "-ec",
             "install -d -m 0755 /data/unifi-packages && tar -xf - -C /data/unifi-packages && sync"],
            input=buffer.getvalue(), stdout=subprocess.DEVNULL, check=True, timeout=900,
        )
    talos.require(packages_on_claim(ns) == PACKAGES, "Copied packages differ")
    print("PASS password present and packages on the Network claim match their pins", flush=True)


def matching_checkpoint(ns, folder):
    """The checkpoint is of this namespace, recent, complete and still current."""
    manifest = json.loads((folder / "manifest.json").read_text())
    talos.require(manifest["namespace"] == ns, "Checkpoint is of another namespace")
    talos.require(
        checkpoint.NETDB not in checkpoint.archived(manifest), "Checkpoint already has Network 11"
    )
    age = checkpoint.now() - dt.datetime.fromisoformat(manifest["finished"])
    talos.require(age < FRESH, "Checkpoint is older than six hours. Take a new one.")
    checkpoint.verify_archives(folder, manifest)
    talos.require(
        checkpoint.same_as(manifest, checkpoint.identity(ns)),
        "Console changed since the checkpoint. Take a new one.",
    )
    return manifest


def upgrade(ns, folder, image):
    talos.target()
    talos.helm_allowed(ns)
    release = same_chart(ns)
    talos.require(not enabled(ns), "Network 11 is already enabled")
    talos.require(has_password(ns), "Run prepare first: no network password")
    talos.require(packages_on_claim(ns) == PACKAGES, "Run prepare first: packages missing")
    before_status = network_status(ns)["server_version"]
    talos.require(before_status.startswith("10."), "Expected Network 10")
    matching_checkpoint(ns, folder)
    before = fingerprints(ns)
    started = time.monotonic()
    postgres_upgrade.helm(
        "-n", ns, "upgrade", RELEASE, str(checkpoint.CHART), "--reuse-values",
        "--set", "network11.enabled=true",
        "--set-string", "network11.postgresImage=" + image,
        "--wait", "--timeout", "40m",
    )
    checkpoint.start(ns)
    after = fingerprints(ns)
    status = network_status(ns)
    talos.require(after == before, "Console identity changed")
    talos.require(
        status["server_version"] == talos_check.NETWORK11 and status["db_connected"],
        "Network 11 is not serving",
    )
    log = execute(ns)("network", MIGRATION_LOG)
    print("\n".join(line for line in log.splitlines() if "summary" in line or "stamped" in line))
    print(
        f"PASS Network {before_status} -> {status['server_version']} in {ns} after "
        f"{round(time.monotonic() - started)} s; previous Helm revision {release['revision']}",
        flush=True,
    )


def compare(ns, before_file, out):
    talos.target()
    before = json.loads(before_file.read_text(encoding="utf-8"))
    identity = fingerprints(ns)
    status = network_status(ns)
    counts, version = execute(ns)(checkpoint.NETDB, PG_COUNTS).splitlines()
    pg = json.loads(counts)
    log = execute(ns)("network", MIGRATION_LOG)
    rows = [
        (name, count, pg.get("config." + name))
        for name, count in sorted(before["mongo"].items())
        if count
    ]
    result = {
        "identity_same": identity == before["identity"],
        "network": {"before": before["status"], "after": status["server_version"],
                    "db_connected": status["db_connected"]},
        "postgres": version,
        "pg_tables": len(pg),
        "pg_rows": sum(pg.values()),
        "collections": rows,
        "migration_log": log.splitlines(),
    }
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k != "collections"}, indent=1))
    for name, a, b in rows:
        mark = "=" if a == b else ("missing" if b is None else "differs")
        print(f"{mark:8} {name}: mongo {a} -> pg {b}")


def rollback(ns, folder):
    talos.target()
    talos.helm_allowed(ns)
    same_chart(ns)
    talos.require(enabled(ns), "Network 11 is not enabled")
    manifest = json.loads((folder / "manifest.json").read_text())
    talos.require(
        checkpoint.NETDB not in checkpoint.archived(manifest),
        "Use the checkpoint taken before the upgrade",
    )
    started = time.monotonic()
    image, affinity = checkpoint.vendor(ns)
    checkpoint.rewind(ns, folder)
    stamp = checkpoint.now().strftime("%Y%m%dT%H%M%SZ")
    moved = checkpoint.run_helper(
        ns, checkpoint.NETDB, image, affinity, True,
        lambda pod: checkpoint.exec_in(
            ns, pod, "sh", "-c", f"STAMP={stamp}\n" + SET_ASIDE
        ).stdout.decode().split(),
    )
    print("set Network 11's", " ".join(moved), f"aside in retired-{stamp}", flush=True)
    postgres_upgrade.helm(
        "-n", ns, "upgrade", RELEASE, str(checkpoint.CHART), "--reuse-values",
        "--set", "network11.enabled=false", "--wait", "--timeout", "40m",
    )
    checkpoint.start(ns)
    status = network_status(ns)
    talos.require(
        checkpoint.same_as(manifest, checkpoint.identity(ns, attempts=10)),
        "Identity or counts differ from the checkpoint",
    )
    print(
        f"PASS rolled {ns} back to {manifest['started']} with Network "
        f"{status['server_version']} in {round(time.monotonic() - started)} s",
        flush=True,
    )


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("action", choices=("baseline", "prepare", "upgrade", "compare", "rollback"))
    p.add_argument("--namespace", default=talos.NS)
    p.add_argument("--out", type=Path)
    p.add_argument("--baseline", type=Path)
    p.add_argument("--packages", type=Path)
    p.add_argument("--checkpoint", type=Path, help="Checkpoint folder taken just before the upgrade")
    p.add_argument("--postgres-image", default=talos_check.POSTGRES)
    a = p.parse_args()
    talos.require(
        a.postgres_image == talos_check.POSTGRES,
        "Use the reviewed image in talos_check.POSTGRES",
    )
    if a.action == "baseline":
        baseline(a.namespace, a.out)
    elif a.action == "prepare":
        prepare(a.namespace, a.packages)
    elif a.action == "upgrade":
        talos.require(a.checkpoint, "Pass --checkpoint")
        upgrade(a.namespace, a.checkpoint, a.postgres_image)
    elif a.action == "compare":
        compare(a.namespace, a.baseline, a.out)
    else:
        talos.require(a.checkpoint, "Pass --checkpoint")
        rollback(a.namespace, a.checkpoint)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
