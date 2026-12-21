"""Verify fresh, isolated kind labs. Never rely on the user's current context."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import time

if __package__:
    from .direct import PIN, snapshot, verify_mongo
else:
    from direct import PIN, snapshot, verify_mongo


WORKERS = ("uos-multi-worker", "uos-multi-worker2", "uos-multi-worker3")


class PeerUnavailable(RuntimeError):
    """A service or a public file may still be reconnecting after a rollout."""


@dataclass(frozen=True)
class Lab:
    namespace: str
    release: str
    workloads: dict[str, set[str]]  # in replacement order
    multi: bool = False

    @property
    def split(self):
        return self.release == "split"

    def check_nodes(self):
        nodes = set(self.kubectl("get", "nodes", "-o", "name").splitlines())
        expected = (
            {"uos-multi-control-plane", *WORKERS}
            if self.multi
            else {"uos-control-plane"}
        )
        if nodes != {"node/" + name for name in expected}:
            raise RuntimeError("Expected the dedicated kind cluster for this lab")

    @property
    def selector(self):
        return f"app.kubernetes.io/instance={self.release}"

    def kubectl(self, *args, timeout=45):
        # Never include command output, identities or logs in a failure message.
        config = (
            Path.home()
            / ".kube"
            / ("uos-multi.yaml" if self.multi else "uos-kind.yaml")
        )
        context = "kind-uos-multi" if self.multi else "kind-uos"
        result = subprocess.run(
            [
                "kubectl",
                "--kubeconfig",
                str(config),
                "--context",
                context,
                "-n",
                self.namespace,
                *args,
            ],
            capture_output=True,
            timeout=timeout,
            text=True,
            errors="replace",
        )
        if result.returncode:
            raise RuntimeError(
                f"kubectl {args[0]} {args[1]} failed ({result.returncode})"
            )
        return result.stdout.strip()

    def execute(self, role, script):
        workload = next(name for name, roles in self.workloads.items() if role in roles)
        try:
            return self.kubectl(
                "exec", workload + "-0", "-c", role, "--", "/bin/bash", "-ec", script
            )
        except RuntimeError as exc:
            raise PeerUnavailable(f"{role} verification failed") from exc


GROUPED = Lab(
    "uos",
    "study",
    {
        "study-mongo": {"mongo"},
        "study-db": {"db"},
        "study-app": {"core", "identity", "tunnel", "rabbit", "network"},
    },
)
SPLIT = Lab(
    "uos-split",
    "split",
    {
        "split-" + role: {role}
        for role in ("tunnel", "rabbit", "identity", "network", "core", "mongo", "db")
    },
)


MULTI = Lab(SPLIT.namespace, SPLIT.release, SPLIT.workloads, multi=True)


def runtime_images(node):
    # kind import wraps the vendor manifest in an index. Kubernetes reports
    # that index as imageID. Match running container IDs to the actual config.
    runtime = subprocess.run(
        ["docker", "exec", node, "crictl", "ps", "-o", "json"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return {c["id"]: c.get("imageId") for c in json.loads(runtime.stdout)["containers"]}


def get_state(lab=GROUPED):
    pods = json.loads(lab.kubectl("get", "pods", "-l", lab.selector, "-o", "json"))
    # Only inspect the fixed lab containers, never a name from a pod spec.
    nodes = WORKERS if lab.multi else ("uos-control-plane",)
    images = {node: runtime_images(node) for node in nodes}
    placement = set()
    state = {}
    addresses = set()
    for pod in pods["items"]:
        name = pod["metadata"]["name"]
        workload = name.removesuffix("-0")
        if (
            name != workload + "-0"
            or workload not in lab.workloads
            or workload in state
            or pod["metadata"].get("deletionTimestamp")
        ):
            raise RuntimeError("Unexpected or terminating pod")
        if lab.split:
            ip = pod["status"].get("podIP")
            if not ip or ip in addresses or pod["spec"].get("hostNetwork"):
                raise RuntimeError("Expected seven distinct pod IPs")
            addresses.add(ip)
        containers = pod["spec"]["containers"]
        if (
            len(containers) != len(lab.workloads[workload])
            or {c["name"] for c in containers} != lab.workloads[workload]
        ):
            raise RuntimeError(f"Unexpected containers in {name}")
        if not all(c["image"].endswith("@" + PIN["manifest"]) for c in containers):
            raise RuntimeError(f"Unexpected image in {name}")
        statuses = pod["status"].get("containerStatuses", [])
        if len(statuses) != len(containers) or not all(c["ready"] for c in statuses):
            raise RuntimeError(f"{name} is not ready")
        node = pod["spec"].get("nodeName", "uos-control-plane")
        if node not in images:
            raise RuntimeError(f"Unexpected node for {name}")
        placement.add(node)
        if any(
            images[node].get(c["containerID"].removeprefix("containerd://"))
            != PIN["config"]
            for c in statuses
        ):
            raise RuntimeError(f"{name} is not running the locked image config")
        state[workload] = (
            pod["metadata"]["uid"],
            sorted(c["containerID"] for c in statuses),
        )
    if set(state) != set(lab.workloads):
        raise RuntimeError("Expected one pod for each component")
    if placement != set(nodes):
        raise RuntimeError("Expected workload pods on all three workers")
    return state


def verify_public_files(execute):
    for path, source, peers in (
        ("/run/unifi-core/jwks.json", "core", ("identity", "network")),
        ("/etc/rabbitmq/ssl/root.cert", "rabbit", ("network",)),
    ):
        command = f"test -s {path} && sha256sum {path}"
        expected = execute(source, command)
        for peer in peers:
            if not expected or execute(peer, command) != expected:
                raise PeerUnavailable(f"{peer} does not have {source}'s public file")


def verify_peers(execute):
    # Same TLS endpoint, using only the identities already mounted in each pod.
    # The JWKS sender must reject anonymous clients and its own (wrong) role.
    probe = r"""
python3 - <<'PY'
import os, socket, ssl
role = os.environ["BRIDGE_ROLE"]
target = "127.0.0.1" if role == "core" else os.environ["RELEASE"] + "-core"
def receives_header(identified):
    ctx = ssl.create_default_context(cafile="/peer/ca.crt")
    if identified:
        ctx.load_cert_chain("/peer/identity.pem")
    with socket.create_connection((target, 21082), timeout=4) as raw:
        try:
            with ctx.wrap_socket(raw, server_hostname="core.uos") as secured:
                return bool(secured.recv(4))
        except ssl.SSLCertVerificationError:
            raise
        except (ssl.SSLError, ConnectionResetError):
            return False
if receives_header(True) != (role == "identity") or receives_header(False):
    raise RuntimeError("Unexpected bridge authentication result")
PY
"""
    for role in ("identity", "core"):
        execute(role, probe)
    print("PASS bridge accepts Identity and rejects missing or wrong role", flush=True)


# Seconds the JSON-RPC probe holds its stream open.
HOLD = 10


def verify_rpc(execute):
    # A local connect alone would pass even if the forwarder lost its backend.
    # Hold the stream without sending any RPC and observe the new accepted
    # socket's inode in the identity pod, then check that it disappears.
    # Each exec can take seconds from a remote workstation, so hold long enough.
    def connections():
        return set(
            execute(
                "identity",
                r"""
            set -o pipefail
            ss -xHn | awk '$1=="u_str" && $2=="ESTAB" && $5=="/run/ulp-go/jsonrpc.sock" {print $6}'
        """,
            ).split()
        )

    baseline = connections()
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(
            execute,
            "core",
            """
            python3 - <<'PY'
import socket
import time
with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(3)
    sock.connect("/run/ulp-go/jsonrpc.sock")
    time.sleep(HOLD)
PY
        """.replace("HOLD", str(HOLD)),
        )
        opened = set()
        while not held.done():
            opened = connections() - baseline
            if opened:
                break
            time.sleep(0.25)
        held.result()
    if not opened:
        raise PeerUnavailable("Identity did not receive the Core JSON-RPC connection")
    deadline = time.monotonic() + HOLD
    while opened <= connections():
        if time.monotonic() >= deadline:
            raise PeerUnavailable("JSON-RPC probe connection did not close")
        time.sleep(0.25)


def verify(lab=GROUPED, reconnect=False):
    state = get_state(lab)
    for roles in lab.workloads.values():
        for role in sorted(roles):
            lab.execute(role, "! grep -x systemd /proc/[0-9]*/comm 2>/dev/null")
    print(
        f"PASS {len(state)} ready pods, seven pinned service containers, no systemd process",
        flush=True,
    )
    verify_mongo(lab.execute)
    # Readiness may precede remote clients reconnecting after a DNS change.
    # Never retry a rollout, image check, Mongo certificate test or identity mismatch.
    deadline = time.monotonic() + (90 if reconnect else 0)
    while True:
        try:
            if lab.split:
                verify_public_files(lab.execute)
                verify_rpc(lab.execute)
            identity = snapshot(lab.execute)
            break
        except PeerUnavailable as exc:
            if time.monotonic() >= deadline:
                raise
            print(f"Waiting for reconnection ({exc})", flush=True)
            time.sleep(3)
    if lab.split:
        if get_state(lab) != state:
            raise RuntimeError("A service restarted during verification")
        print(
            "PASS public keys, broker root and Core to Identity JSON-RPC transport",
            flush=True,
        )
    return state, identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--split",
        action="store_true",
        help="check the seven-pod split release in uos-split instead of study in uos",
    )
    target.add_argument(
        "--multi", action="store_true", help="check the split lab on kind-uos-multi"
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="roll each StatefulSet in this fresh lab, with downtime",
    )
    args = parser.parse_args()
    lab = MULTI if args.multi else SPLIT if args.split else GROUPED
    kubectl = lab.kubectl
    lab.check_nodes()
    previous, identity = verify(lab)
    if lab.split:
        verify_peers(lab.execute)
    if not args.replace:
        return
    for name in lab.workloads:
        print(f"Replacing {name} and checking recovery", flush=True)
        kubectl("rollout", "restart", "statefulset/" + name)
        kubectl("rollout", "status", "statefulset/" + name, "--timeout=5m", timeout=320)
        kubectl(
            "wait",
            "pod",
            "-l",
            lab.selector,
            "--for=condition=Ready",
            "--timeout=2m",
            timeout=135,
        )
        current, observed = verify(lab, reconnect=True)
        if name == lab.release + "-db":
            startup = kubectl("logs", name + "-0", "-c", "db")
            if (
                "database system was shut down at" not in startup
                or "automatic recovery in progress" in startup
            ):
                raise RuntimeError("PostgreSQL did not report a clean shutdown")
            print("PASS clean PostgreSQL restart", flush=True)
        changed = {k for k in current if current[k][0] != previous[k][0]}
        if changed != {name}:
            raise RuntimeError("Unexpected pod replacement")
        if lab.split and any(current[k] != previous[k] for k in current if k != name):
            raise RuntimeError("A different service container restarted")
        if observed != identity:
            raise RuntimeError("Application identity, broker CA or database changed")
        print(f"PASS {name} replaced, identities retained", flush=True)
        previous = current


if __name__ == "__main__":
    main()
