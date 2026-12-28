"""Verify a fresh or explicitly configured UOS install on the Talos lab."""

import argparse
import json
import os
import re
import subprocess
import sys

if __package__:
    from . import kind_check as check, talos
else:
    import kind_check as check
    import talos


REPO = os.environ.get("UOS_IMAGE_REPOSITORY", "registry.example.org/uos-lab-server")
ROLES = {name.removeprefix("split-") for name in check.SPLIT.workloads}
# Network 11's own PostgreSQL, present only with chart mode network11.
NETDB = "netdb"
NETWORK11 = "11.1.65"
# Copies pg_dump and pg_restore of NETDB's version into the Network pod.
PG_CLIENT = "postgres-client"
# unifi-directory, a second container in the identity pod with chart mode directory.
DIRECTORY = "directory"
UNAUTHORIZED = "CODE_DIRECTORY_U_UNAUTHORIZED"
# The chart's database.image and network11.postgresImage: upstream PostgreSQL
# for Core and Identity in place of the vendor's 14, and for Network 11. Only
# db and netdb may run it, and Network's init container that copies its client
# tools, and only at this reviewed digest.
POSTGRES = os.environ.get(
    "UOS_POSTGRES_IMAGE",
    "docker.io/library/postgres@sha256:f8f9045d6c44914ba11f543c384de341695e210d2af440c6b82a409de20a80c6",
)


def execute(role, script, container=None):
    talos.require(role in ROLES | {NETDB}, "Unknown role")
    talos.require(container in (None, DIRECTORY) and (not container or role == "identity"),
                  "Unknown container")
    try:
        return talos.kube(
            "-n",
            talos.NS,
            "exec",
            f"split-{role}-0",
            "-c",
            container or role,
            "--",
            "/bin/bash",
            "-ec",
            script,
        )
    except subprocess.SubprocessError as exc:
        raise check.PeerUnavailable(f"Check failed for {role}") from exc


def verify_pod(pod, workers):
    require = talos.require
    spec, status = pod["spec"], pod["status"]
    role = pod["metadata"]["labels"]["app.kubernetes.io/component"]
    require(
        role in ROLES | {NETDB}
        and pod["metadata"]["name"] == f"split-{role}-0"
        and not pod["metadata"].get("deletionTimestamp"),
        "Unexpected pod",
    )
    require(
        spec["nodeName"] in workers
        and not spec.get("hostNetwork")
        and spec["automountServiceAccountToken"] is False,
        "Unexpected host or service account",
    )
    names = [c["name"] for c in spec["containers"]]
    init = {"core": (["wait-for-db"],), "identity": (["wait-for-db"],), "network": ([], [PG_CLIENT])}
    require(
        (names == [role] or role == "identity" and names == [role, DIRECTORY])
        and [c["name"] for c in spec.get("initContainers", [])]
        in init.get(role, ([],)),
        "Unexpected container",
    )
    image = REPO + "@" + check.PIN["manifest"]
    main = spec["containers"][0]["image"]
    upstream = role in {"db", NETDB} and main == POSTGRES
    require(
        (main == image and role != NETDB or upstream)
        and all(c["image"] == image for c in spec["containers"][1:])
        and all(
            c["image"] == (POSTGRES if c["name"] == PG_CLIENT else image)
            for c in spec.get("initContainers", [])
        ),
        "Unexpected image",
    )
    containers = {c["name"]: c for c in status.get("containerStatuses", [])}
    require(
        set(containers) == set(names) and all(c["ready"] for c in containers.values()),
        f"{role} not ready",
    )
    running = containers[role]
    accepted = (
        {POSTGRES.split("@")[1]}
        if upstream
        else {check.PIN["manifest"], check.PIN["config"]}
    )
    vendor = {check.PIN["manifest"], check.PIN["config"]}
    require(
        running["imageID"].split("@")[-1].removeprefix("containerd://") in accepted
        and all(
            c["imageID"].split("@")[-1].removeprefix("containerd://") in vendor
            for name, c in containers.items()
            if name != role
        ),
        f"Unexpected running image for {role}",
    )
    volumes = [
        v["persistentVolumeClaim"]["claimName"]
        for v in spec["volumes"]
        if "persistentVolumeClaim" in v
    ]
    require(
        volumes == ([] if role == "tunnel" else [f"state-split-{role}-0"]),
        "Unexpected claims",
    )
    return role, (
        spec["nodeName"],
        status["podIP"],
        pod["metadata"]["uid"],
        running["containerID"],
        *(containers[name]["containerID"] for name in names[1:]),
    )


def state():
    nodes = talos.get("nodes")["items"]
    eligible = {
        n["metadata"]["name"]
        for n in nodes
        if n["metadata"]["labels"].get(talos.DISK) == "true"
        and n["metadata"]["labels"].get(talos.POOL) != "ci"
        and "node-role.kubernetes.io/control-plane" not in n["metadata"]["labels"]
    }
    pods = talos.get("pods", "-n", talos.NS)["items"]
    observed = dict(verify_pod(p, eligible) for p in pods)
    roles = ROLES | ({NETDB} if NETDB in observed else set())
    talos.require(
        len(pods) == len(roles)
        and set(observed) == roles
        and len({s[1] for s in observed.values()}) == len(roles),
        "Expected seven pods, eight with Network 11",
    )
    return observed


def verify_network11(execute):
    """Network 11 serves from its own database and no longer from MongoDB."""
    version = execute(
        "network",
        "curl -fsS --max-time 3 http://127.0.0.1:8081/status | "
        "jq -er '.meta | select(.db_connected) | .server_version'",
    ).strip()
    talos.require(version == NETWORK11, "Network 11 is not serving")
    # pg_dump refuses a newer server, and Network needs it before a migration.
    client = execute("network", "pg_dump --version; pg_restore --version")
    server = execute(NETDB, "echo $PG_MAJOR").strip()
    talos.require(
        server and re.findall(r"\(PostgreSQL\) (\d+)\.", client) == [server] * 2,
        "Network's PostgreSQL tools do not match its database",
    )
    tables = execute(
        NETDB,
        "runuser -u postgres -- psql -XAtq -d unifi-network -c "
        "\"select count(*) from information_schema.tables where table_schema = 'config'\"",
    ).strip()
    talos.require(tables.isdigit() and int(tables) > 0, "No Network 11 configuration")
    execute("network", "test -s /data/unifi/data/db_migrator/version")
    # A 200 from Network and a 401 from Core cover the route up to the session.
    execute(
        "core",
        "ui=http://127.0.0.1:8081/app-unifi; "
        "index=$(curl -fsS --max-time 10 $ui/manifest.json | jq -er .uiIndex); "
        "curl -fsS --max-time 10 -o /dev/null $ui/$index; "
        "nginx -T 2>/dev/null | grep -qF 'location ~ ^/app-assets/network/'; "
        "curl -ksS --max-time 10 -o /dev/null -D - https://127.0.0.1/app-assets/network/$index | "
        "tr -d '\\r' | awk 'NR == 1 && $2 == 401 {a = 1} "
        "tolower($0) == \"cache-control: no-store\" {b = 1} END {exit !(a && b)}'",
    )
    print("PASS Core serves the running Network's own UI, signed-in sessions only", flush=True)
    print(f"PASS Network {version} on its own PostgreSQL with {tables} configuration tables", flush=True)


def verify_directory(execute):
    """unifi-directory answers ULP locally and Core over the bridge, from its database."""
    probe = (
        "curl -fsS --max-time 5 http://127.0.0.1:13080/api/v1/admin/ldap/config/base"
        f" | grep -qF {UNAUTHORIZED}"
    )
    execute("identity", probe)
    execute("core", probe)
    tables = execute(
        "db",
        "runuser -u postgres -- psql -XAtq -d unifi-directory -c "
        "\"select count(*) from information_schema.tables where table_schema = 'public'\"",
    ).strip()
    talos.require(tables.isdigit() and int(tables) > 0, "No directory tables")
    owner = execute(
        "db",
        "runuser -u postgres -- psql -XAtq -c "
        "\"select pg_get_userbyid(datdba) from pg_database where datname = 'unifi-directory'\"",
    ).strip()
    talos.require(owner == "unifi-directory", "Unexpected directory database owner")
    print(f"PASS directory answers Identity and Core, {tables} tables in its own database", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--configured",
        action="store_true",
        help="Require completed owner setup instead of fresh installation state.",
    )
    parser.add_argument(
        "--namespace",
        default=talos.NS,
        help="Check a restored copy instead of the console.",
    )
    parser.add_argument(
        "--one-copy",
        action="store_true",
        help="Accept volumes with one running copy, after moving off a dead worker.",
    )
    args = parser.parse_args()
    talos.NS = args.namespace
    talos.target()
    before = state()
    pvcs = talos.get("pvc", "-n", talos.NS)["items"]
    claimed = set(talos.SIZES) | ({NETDB} if NETDB in before else set())
    talos.require(
        {p["metadata"]["name"] for p in pvcs}
        == {f"state-split-{role}-0" for role in claimed},
        "Unexpected PVC set",
    )
    for pvc in pvcs:
        meta = pvc["metadata"]
        handle = talos.binding(meta["name"], meta["uid"])
        role = meta["name"].removeprefix("state-split-").removesuffix("-0")
        talos.verify_volume(handle, before[role][0], 1 if args.one_copy else 2)
    for role in sorted(before):
        execute(role, "! grep -x systemd /proc/[0-9]*/comm 2>/dev/null")
    check.verify_mongo(execute)
    check.verify_public_files(execute)
    check.verify_peers(execute)
    check.verify_rpc(execute)
    check.snapshot(execute, configured=args.configured, legacy=NETDB not in before)
    if NETDB in before:
        verify_network11(execute)
    if len(before["identity"]) > 4:
        verify_directory(execute)
    talos.require(before == state(), "Pods changed during verification")
    mode = "configured" if args.configured else "fresh"
    print(
        f"PASS {len(before)} pinned pods without systemd, {len(pvcs)} replicated claims "
        f"and {mode} console APIs"
    )
    print(json.dumps({k: v[0] for k, v in before.items()}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
