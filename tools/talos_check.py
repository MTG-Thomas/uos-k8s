"""Verify a fresh or explicitly configured UOS install on the Talos lab."""

import argparse
import json
import os
import subprocess
import sys

if __package__:
    from . import kind_check as check, talos
else:
    import kind_check as check
    import talos


REPO = os.environ.get("UOS_IMAGE_REPOSITORY", "registry.example.org/uos-lab-server")
ROLES = {name.removeprefix("split-") for name in check.SPLIT.workloads}
# The chart's database.image: upstream PostgreSQL for Core and Identity in place
# of the vendor's 14. Only db may run it, and only at this reviewed digest.
POSTGRES = os.environ.get(
    "UOS_POSTGRES_IMAGE",
    "docker.io/library/postgres@sha256:f8f9045d6c44914ba11f543c384de341695e210d2af440c6b82a409de20a80c6",
)


def execute(role, script):
    talos.require(role in ROLES, "Unknown role")
    try:
        return talos.kube(
            "-n",
            talos.NS,
            "exec",
            f"split-{role}-0",
            "-c",
            role,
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
        role in ROLES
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
    require(
        [c["name"] for c in spec["containers"]] == [role]
        and [c["name"] for c in spec.get("initContainers", [])]
        == (["wait-for-db"] if role in {"core", "identity"} else []),
        "Unexpected container",
    )
    image = REPO + "@" + check.PIN["manifest"]
    main = spec["containers"][0]["image"]
    upstream = role == "db" and main == POSTGRES
    require(
        (main == image or upstream)
        and all(c["image"] == image for c in spec.get("initContainers", [])),
        "Unexpected image",
    )
    containers = status.get("containerStatuses", [])
    require(len(containers) == 1 and containers[0]["ready"], f"{role} not ready")
    running = containers[0]
    accepted = (
        {POSTGRES.split("@")[1]}
        if upstream
        else {check.PIN["manifest"], check.PIN["config"]}
    )
    require(
        running["imageID"].split("@")[-1].removeprefix("containerd://") in accepted,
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
    talos.require(
        len(pods) == 7
        and set(observed) == ROLES
        and len({s[1] for s in observed.values()}) == 7
        and len({s[0] for s in observed.values()}) >= 2,
        "Expected seven pods over multiple workers",
    )
    return observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--configured",
        action="store_true",
        help="Require completed owner setup instead of fresh installation state.",
    )
    args = parser.parse_args()
    talos.target()
    before = state()
    pvcs = talos.get("pvc", "-n", talos.NS)["items"]
    talos.require(
        {p["metadata"]["name"] for p in pvcs}
        == {f"state-split-{role}-0" for role in talos.SIZES},
        "Unexpected PVC set",
    )
    for pvc in pvcs:
        meta = pvc["metadata"]
        handle = talos.binding(meta["name"], meta["uid"])
        role = meta["name"].removeprefix("state-split-").removesuffix("-0")
        talos.verify_volume(handle, before[role][0])
    for role in sorted(ROLES):
        execute(role, "! grep -x systemd /proc/[0-9]*/comm 2>/dev/null")
    check.verify_mongo(execute)
    check.verify_public_files(execute)
    check.verify_peers(execute)
    check.verify_rpc(execute)
    check.snapshot(execute, configured=args.configured)
    talos.require(before == state(), "Pods changed during verification")
    mode = "configured" if args.configured else "fresh"
    print(
        f"PASS seven pinned pods without systemd, six replicated claims and {mode} console APIs"
    )
    print(json.dumps({k: v[0] for k, v in before.items()}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
