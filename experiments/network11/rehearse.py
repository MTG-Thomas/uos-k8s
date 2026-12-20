"""Rehearse Network 11 on a console restored by `tools/checkpoint.py restore`.

baseline  record identity fingerprints and per-collection counts in MongoDB
prepare   add a `network` password to the restored Secret and copy the two
          hash-pinned packages onto the Network claim
upgrade   enable chart mode network11 with an upstream PostgreSQL image
compare   check identity again and compare MongoDB counts with PostgreSQL

Refuses any namespace without the restore label. Prints counts and hashes,
never row contents or credentials.
"""

import argparse
import base64
import io
import json
import secrets
import subprocess
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import checkpoint  # noqa: E402
import talos  # noqa: E402
from direct import snapshot  # noqa: E402

PACKAGES = {
    "unifi-matter-controller-1.0.3.deb": "e13e0ec75340a0bcb56b900c55663382411915c57a89449677a1e1eb11b19186",
    "unifi-11.1.61.deb": "3f83b641128fac9f8ef7516ad2d42cb7d329a5b88ce7cba7689bb0fd733ba1c2",
}
RELEASE = checkpoint.RELEASE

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


def guard(ns):
    talos.target()
    talos.require(ns != talos.NS, "Refusing the source namespace")
    labels = talos.get("namespace", ns)["metadata"].get("labels", {})
    talos.require("uos.example.org/restore-of" in labels, "Not a restored namespace")


def execute(ns):
    return checkpoint.executor(ns)


def fingerprints(ns):
    for attempt in range(10):
        try:
            return list(snapshot(execute(ns), configured=True))
        except subprocess.SubprocessError:
            if attempt == 9:
                raise
            time.sleep(30)


def baseline(ns, out):
    guard(ns)
    record = {
        "identity": fingerprints(ns),
        "mongo": json.loads(execute(ns)("tunnel", MONGO_COUNTS)),
        "status": json.loads(
            execute(ns)("network", "curl -fsS http://127.0.0.1:8081/status")
        )["meta"]["server_version"],
    }
    out.write_text(json.dumps(record, indent=2) + "\n")
    nonzero = {k: v for k, v in record["mongo"].items() if v}
    print(f"PASS baseline Network {record['status']}, {len(nonzero)} non-empty collections", flush=True)


def prepare(ns, packages):
    guard(ns)
    for name, digest in PACKAGES.items():
        talos.require(checkpoint.sha256(packages / name) == digest, f"{name} hash mismatch")
    secret = talos.get("secret", "-n", ns, "uos-auth")
    if "network" not in secret["data"]:
        # Generated here and sent on stdin. Never printed or written to disk.
        secret["data"]["network"] = base64.b64encode(secrets.token_hex(32).encode()).decode()
        subprocess.run(
            [*talos.K, "-n", ns, "replace", "-f", "-"],
            input=json.dumps(secret).encode(), stdout=subprocess.DEVNULL, check=True,
        )
        print("added a network database password to uos-auth", flush=True)
    del secret
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in PACKAGES:
            info = tar.gettarinfo(str(packages / name), arcname=name)
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mode = 0o644
            with open(packages / name, "rb") as f:
                tar.addfile(info, f)
    buffer.seek(0)
    pod = f"{RELEASE}-network-0"
    subprocess.run(
        [*talos.K, "-n", ns, "exec", "-i", pod, "-c", "network", "--", "/bin/bash", "-ec",
         "install -d -m 0755 /data/unifi-packages && tar -xf - -C /data/unifi-packages"],
        input=buffer.getvalue(), stdout=subprocess.DEVNULL, check=True, timeout=900,
    )
    sums = execute(ns)("network", "cd /data/unifi-packages && sha256sum " + " ".join(PACKAGES))
    found = {line.split()[1]: line.split()[0] for line in sums.splitlines()}
    talos.require(found == PACKAGES, "Copied packages differ")
    print("PASS packages on the Network claim match their pins", flush=True)


def upgrade(ns, image):
    guard(ns)
    started = time.monotonic()
    subprocess.run(
        ["helm", "--kube-context", talos.CONTEXT, "-n", ns, "upgrade", RELEASE,
         str(checkpoint.CHART), "--reuse-values", "--set", "network11.enabled=true",
         "--set-string", "network11.postgresImage=" + image, "--wait", "--timeout", "40m"],
        check=True, stdout=subprocess.DEVNULL,
    )
    print(f"PASS upgraded {ns} to Network 11 in {round(time.monotonic() - started)} s", flush=True)


def compare(ns, before_file, out):
    guard(ns)
    before = json.loads(before_file.read_text())
    identity = fingerprints(ns)
    status = json.loads(execute(ns)("network", "curl -fsS http://127.0.0.1:8081/status"))["meta"]
    counts, version = execute(ns)("netdb", PG_COUNTS).splitlines()
    pg = json.loads(counts)
    log = execute(ns)(
        "network",
        "grep -hE 'Phase 1 execution summary|version file stamped|Phase 0 migration|"
        "failed|FAILED|Migration decision' /data/unifi/logs/migration.log | cut -c1-240 | tail -20",
    )
    rows = []
    for name, count in sorted(before["mongo"].items()):
        if not count:
            continue
        target = pg.get("config." + name)
        rows.append((name, count, target))
    result = {
        "identity_same": identity == before["identity"],
        "identity_changed": [i for i, (a, b) in enumerate(zip(identity, before["identity"])) if a != b],
        "network": {"before": before["status"], "after": status["server_version"],
                    "db_connected": status["db_connected"]},
        "postgres": version,
        "pg_tables": len(pg),
        "pg_rows": sum(v for v in pg.values()),
        "collections": rows,
        "migration_log": log.splitlines(),
    }
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "collections"}, indent=1))
    for name, a, b in rows:
        mark = "=" if a == b else ("missing" if b is None else "differs")
        print(f"{mark:8} {name}: mongo {a} -> pg {b}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("baseline", "prepare", "upgrade", "compare"))
    p.add_argument("--namespace", required=True)
    p.add_argument("--out", type=Path)
    p.add_argument("--baseline", type=Path)
    p.add_argument("--packages", type=Path)
    p.add_argument("--postgres-image")
    a = p.parse_args()
    if a.action == "baseline":
        baseline(a.namespace, a.out)
    elif a.action == "prepare":
        prepare(a.namespace, a.packages)
    elif a.action == "upgrade":
        upgrade(a.namespace, a.postgres_image)
    else:
        compare(a.namespace, a.baseline, a.out)


if __name__ == "__main__":
    main()
