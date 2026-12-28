"""Qualification for the UOS lab on the shared Talos cluster. No vendor image required."""

import argparse
import ipaddress
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from functools import cache

ROOT = Path(__file__).resolve().parents[1]


@cache
def sizes():
    import yaml  # only the install and claim checks need PyYAML

    return yaml.safe_load((ROOT / "talos/values.yaml").read_text())["storage"]


# Network 11's database claim, from chart mode network11. Not part of a
# fresh install, so it is not in talos/values.yaml.
NETDB_SIZE = "8Gi"


def claim_size(role):
    return NETDB_SIZE if role == "netdb" else sizes()[role]


def __getattr__(name):
    if name == "SIZES":
        return sizes()
    raise AttributeError(name)


# Override both for another cluster. The kube-system UID guards against the wrong context.
SYSTEM_UID = os.environ.get("UOS_CLUSTER_UID", "00000000-0000-0000-0000-000000000000")
CONTEXT = os.environ.get("UOS_KUBE_CONTEXT", "talos-lab")
# UOS_IN_CLUSTER=1 uses the pod's service account, as the scheduled checkpoint does.
IN_CLUSTER = os.environ.get("UOS_IN_CLUSTER") == "1"
K = ["kubectl"] if IN_CLUSTER else ["kubectl", "--kubeconfig", str(Path.home() / ".kube/config"), "--context", CONTEXT]
PYTHON = "docker.io/library/python:3.13.7-alpine3.22@sha256:527c28b29498575b851ad88e7522ac7201bbd9e920d2c11b00ff2b39b315f5f8"
DISK = "node.longhorn.io/create-default-disk"
POOL = "bifrost.example.org/workload"
HOST = "kubernetes.io/hostname"
ZONE = "topology.kubernetes.io/zone"
NS = "uos-lab"
SC = "longhorn-replicated-2"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def kube(*args, obj=None, timeout=60):
    proc = subprocess.run(
        [*K, f"--request-timeout={timeout}s", *args],
        text=True,
        input=json.dumps(obj) if obj else None,
        stdout=subprocess.PIPE,
        check=True,
        timeout=timeout + 15,
    )
    return proc.stdout.strip()


def get(*args):
    return json.loads(kube("get", *args, "-o", "json"))


HELMRELEASE = "helmreleases.helm.toolkit.fluxcd.io"


def flux_release(ns, name="split"):
    """The Flux HelmRelease that owns this Helm release, or None."""
    if not kube("get", "crd", HELMRELEASE, "--ignore-not-found", "-o", "name"):
        return None
    found = [
        r
        for r in get(HELMRELEASE, "-A")["items"]
        if r["spec"].get("releaseName") == name
        and r["spec"].get("targetNamespace", r["metadata"]["namespace"]) == ns
    ]
    require(len(found) < 2, "More than one HelmRelease owns this release")
    return found[0] if found else None


def helm_allowed(ns):
    """Flux would revert a manual Helm change, or upgrade in the middle of one."""
    release = flux_release(ns)
    if release and not release["spec"].get("suspend"):
        meta = release["metadata"]
        raise RuntimeError(
            f"Flux owns this release. Suspend HelmRelease {meta['namespace']}/{meta['name']} "
            "first, and put the same change in Git before resuming it."
        )


def create(obj):
    meta = json.loads(kube("create", "-f", "-", "-o", "json", obj=obj))["metadata"]
    print(obj["kind"], meta["name"], flush=True)
    return meta["uid"]


def target():
    require(
        get("namespace", "kube-system")["metadata"]["uid"] == SYSTEM_UID,
        "Wrong cluster",
    )
    nodes = get("nodes")["items"]
    workers = {}
    for node in nodes:
        labels = node["metadata"]["labels"]
        if (
            labels.get(DISK) == "true"
            and labels.get(POOL) != "ci"
            and labels.get("kubernetes.io/arch") == "amd64"
            and labels.get(ZONE)
            and "node-role.kubernetes.io/control-plane" not in labels
            and not node["spec"].get("unschedulable")
            and not node["spec"].get("taints")
            and any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in node["status"]["conditions"]
            )
        ):
            workers[labels[HOST]] = labels[ZONE]
    require(len(set(workers.values())) >= 2, "Need eligible workers in two zones")
    first = sorted(workers)[0]
    second = next(w for w in sorted(workers) if workers[w] != workers[first])
    print(f"Verified {CONTEXT}, test workers {first} and {second}", flush=True)
    return first, second


def pod(ns, name, node, code, *args):
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"namespace": ns, "name": name, "labels": {"probe": name}},
        "spec": {
            "nodeSelector": {HOST: node, DISK: "true"},
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": 2,
            "activeDeadlineSeconds": 900,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 65532,
                "runAsGroup": 65532,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "probe",
                    "image": PYTHON,
                    "command": ["python", "-I", "-B", "-u", "-c", code, *args],
                    "securityContext": {
                        "capabilities": {"drop": ["ALL"]},
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                    },
                    "resources": {
                        "requests": {"cpu": "20m", "memory": "24Mi"},
                        "limits": {"cpu": "200m", "memory": "64Mi"},
                    },
                }
            ],
        },
    }


SERVER = """
import socket, time
with socket.create_server(("0.0.0.0", 18080)) as listener:
    while True:
        client, _ = listener.accept()
        with client:
            client.sendall(b"uos-probe")
"""
CONNECT = """
import socket, sys
try:
    with socket.create_connection((sys.argv[1], 18080), timeout=3) as s:
        if s.makefile("rb").read(9) != b"uos-probe":
            raise RuntimeError("Unexpected test endpoint")
        print("allowed")
except TimeoutError:
    print("timeout")
"""


def network():
    server, client = target()
    suffix = secrets.token_hex(5)
    inside, outside = [f"uos-test-{suffix}-{x}" for x in ("in", "out")]
    created = []
    try:
        for ns in (inside, outside):
            create(
                {
                    "apiVersion": "v1",
                    "kind": "Namespace",
                    "metadata": {
                        "name": ns,
                        "labels": {
                            "pod-security.kubernetes.io/enforce": "restricted",
                            "uos-lab-test": suffix,
                        },
                    },
                }
            )
            created.append(ns)
        create(pod(inside, "server", server, SERVER))
        create(pod(outside, "client", client, "import time; time.sleep(850)"))
        for ns in created:
            kube(
                "-n",
                ns,
                "wait",
                "--for=condition=Ready",
                "pod",
                "--all",
                "--timeout=150s",
                timeout=180,
            )
        ip = str(
            ipaddress.ip_address(get("pod", "server", "-n", inside)["status"]["podIP"])
        )

        def connect(label):
            result = kube(
                "-n", outside, "exec", "client", "--", "python", "-I", "-c", CONNECT, ip
            )
            print(f"{label}: {result}", flush=True)
            return result

        require(connect("baseline") == "allowed", "Baseline failed")
        denied = []
        for direction, ns in (("Ingress", inside), ("Egress", outside)):
            create(
                {
                    "apiVersion": "networking.k8s.io/v1",
                    "kind": "NetworkPolicy",
                    "metadata": {"namespace": ns, "name": "deny"},
                    "spec": {"podSelector": {}, "policyTypes": [direction]},
                }
            )
            time.sleep(10)
            results = [connect(direction) for _ in range(3)]
            denied.append(results == ["timeout"] * 3)
            kube("-n", ns, "delete", "networkpolicy", "deny")
            time.sleep(5)
            require(connect("restored") == "allowed", "Restored control failed")
        require(all(denied), "Isolation failed. Do not start UOS.")
    finally:
        for ns in reversed(created):
            require(
                get("ns", ns)["metadata"]["labels"].get("uos-lab-test") == suffix,
                "Unexpected test namespace",
            )
            kube("delete", "namespace", ns, "--wait=false")
        for ns in created:
            kube("wait", "--for=delete", "namespace", ns, "--timeout=120s", timeout=145)
            print(f"Removed {ns}", flush=True)


CLAIM = "state-split-identity-0"
LH = "longhorn-system"

IO = """
import os, sys, time
from pathlib import Path
stamp = Path("/state") / (".uos-test-" + sys.argv[1])
if sys.argv[2] == "write":
    with stamp.open("xb") as f:
        f.write(sys.argv[1].encode())
        f.flush()
        os.fsync(f.fileno())
else:
    if stamp.read_bytes() != sys.argv[1].encode():
        raise RuntimeError("Incorrect marker")
    stamp.unlink()
fd = os.open(stamp.parent, os.O_DIRECTORY)
os.fsync(fd)
os.close(fd)
print("verified", sys.argv[2])
time.sleep(850)
"""


def verify_volume(handle, node, copies=2):
    """Two healthy copies in two zones. One is enough while a storage worker is away."""
    state = {1: ("healthy", "degraded"), 2: ("healthy",)}[copies]
    zones = {
        n["metadata"]["name"]: n["metadata"]["labels"].get(ZONE)
        for n in get("nodes")["items"]
    }
    until = time.monotonic() + 300
    while time.monotonic() < until:
        vol = get("volumes.longhorn.io", handle, "-n", LH)
        replicas = get(
            "replicas.longhorn.io", "-l", f"longhornvolume={handle}", "-n", LH
        )
        running = {
            r["spec"]["nodeID"]
            for r in replicas["items"]
            if r["spec"]["volumeName"] == handle
            and r["status"]["currentState"] == "running"
            and not r["spec"].get("failedAt")
        }
        status = vol["status"]
        if (
            status.get("state") == "attached"
            and status.get("currentNodeID") == node
            and status.get("robustness") in state
            and vol["spec"]["numberOfReplicas"] == 2
            and len(running) in range(copies, 3)
            and all(zones.get(r) for r in running)
            and len({zones[r] for r in running}) == len(running)
        ):
            print(
                handle,
                node,
                status["robustness"],
                sorted((r, zones[r]) for r in running),
                flush=True,
            )
            return
        time.sleep(5)
    raise RuntimeError(f"No healthy pair across zones for {handle}")


def check_storage_class():
    sc = get("sc", SC)
    require(
        sc["provisioner"] == "driver.longhorn.io"
        and sc["reclaimPolicy"] == "Retain"
        and sc["parameters"]["numberOfReplicas"] == "2"
        and sc["volumeBindingMode"] == "WaitForFirstConsumer",
        "Unexpected storage class",
    )


def storage():
    """First install only. Retain the empty Identity claim for the split release."""
    first, second = target()
    check_storage_class()
    create(
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": NS,
                "labels": {
                    "app.kubernetes.io/name": "uos-direct",
                    "pod-security.kubernetes.io/enforce": "baseline",
                    "pod-security.kubernetes.io/audit": "restricted",
                    "pod-security.kubernetes.io/warn": "restricted",
                },
            },
        }
    )
    create(
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "default-deny", "namespace": NS},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
        }
    )
    prepare("identity", first, second)


PROOF = "uos-lab/checked-volume"


def binding(claim, uid):
    pvc = get("pvc", claim, "-n", NS)
    handle = "pvc-" + uid
    require(
        pvc["metadata"]["uid"] == uid
        and pvc["spec"]["volumeName"] == handle
        and pvc["status"]["phase"] == "Bound"
        and pvc["spec"]["storageClassName"] == SC,
        f"Unexpected binding for {claim}",
    )
    pv = get("pv", handle)
    spec = pv["spec"]
    require(
        spec["claimRef"]["uid"] == uid
        and spec["claimRef"]["namespace"] == NS
        and spec["claimRef"]["name"] == claim
        and spec["persistentVolumeReclaimPolicy"] == "Retain"
        and spec["csi"]["driver"] == "driver.longhorn.io"
        and spec["csi"]["volumeHandle"] == handle
        and pv["metadata"]["annotations"]["pv.kubernetes.io/provisioned-by"]
        == "driver.longhorn.io"
        and spec["capacity"]["storage"]
        == claim_size(claim.removeprefix("state-split-").removesuffix("-0")),
        "Unexpected PV",
    )
    return handle


def record(claim, uid):
    handle = binding(claim, uid)
    kube("-n", NS, "annotate", "pvc", claim, f"{PROOF}={handle}")


def remaining():
    first, second = target()
    check_storage_class()
    require(
        not get("pods", "-n", NS)["items"] and not get("sts", "-n", NS)["items"],
        "Expected an unused lab",
    )
    policies = get("networkpolicy", "-n", NS)["items"]
    require(
        len(policies) == 1 and policies[0]["metadata"]["name"] == "default-deny",
        "Unexpected namespace policies",
    )
    policy = policies[0]["spec"]
    require(
        policy["podSelector"] == {}
        and set(policy["policyTypes"]) == {"Ingress", "Egress"}
        and not policy.get("ingress")
        and not policy.get("egress"),
        "Missing namespace isolation",
    )
    pvcs = get("pvc", "-n", NS)["items"]
    done = set()
    for pvc in pvcs:
        meta = pvc["metadata"]
        claim = meta["name"]
        require(claim in {f"state-split-{role}-0" for role in sizes()}, "Foreign claim")
        require(
            meta.get("annotations", {}).get(PROOF) == binding(claim, meta["uid"]),
            f"Incomplete probe for {claim}. Reconcile the retained volume before continuing.",
        )
        done.add(claim)
    require(CLAIM in done, "Missing initial Identity claim")
    for i, role in enumerate(("mongo", "db", "network", "core", "rabbit")):
        if f"state-split-{role}-0" in done:
            continue
        prepare(role, first if i % 2 else second, second if i % 2 else first)


def prepare(role, first, second):
    # Only mount claims created by this invocation. Never open existing state.
    stamp = secrets.token_hex(8)
    claim = f"state-split-{role}-0"
    uid = create(
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {
                "name": claim,
                "namespace": NS,
                "labels": {
                    "app.kubernetes.io/name": "uos-direct",
                    "app.kubernetes.io/component": role,
                    "app.kubernetes.io/instance": "split",
                },
            },
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": SC,
                "resources": {"requests": {"storage": sizes()[role]}},
            },
        }
    )
    for mode, node in (("bind", first), ("write", first), ("read", second)):
        if mode != "bind":
            binding(claim, uid)
        name = f"volume-{mode}-{stamp}"
        probe = "import time; time.sleep(850)" if mode == "bind" else IO
        p = pod(NS, name, node, probe, stamp, mode)
        if mode != "bind":
            p["spec"]["securityContext"]["fsGroup"] = 65532
        p["spec"]["volumes"] = [
            {
                "name": "data",
                "persistentVolumeClaim": {
                    "claimName": claim,
                    "readOnly": mode == "bind",
                },
            }
        ]
        p["spec"]["containers"][0]["volumeMounts"] = [
            {"name": "data", "mountPath": "/state", "readOnly": mode == "bind"}
        ]
        create(p)
        try:
            kube(
                "-n",
                NS,
                "wait",
                "--for=condition=Ready",
                f"pod/{name}",
                "--timeout=420s",
                timeout=450,
            )
            handle = binding(claim, uid)
            if mode == "bind":
                continue
            verify_volume(handle, node)
            for _ in range(12):
                result = kube("-n", NS, "logs", name)
                if result:
                    break
                time.sleep(2)
            require(result == f"verified {mode}", f"Failed {mode}")
            print(f"Verified {mode} on {node}", flush=True)
        finally:
            kube("-n", NS, "delete", "pod", name, "--timeout=150s", timeout=180)
    record(claim, uid)
    print(f"Retained {NS}/{claim}, no test marker or consumer", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "check", choices=["network", "first-volume", "remaining-volumes"]
    )
    args = parser.parse_args()
    try:
        if args.check == "network":
            network()
        elif args.check == "first-volume":
            storage()
        else:
            remaining()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
