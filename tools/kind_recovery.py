"""Exercise placement and a worker interruption only on the local four-node kind lab."""

import argparse
import json
from pathlib import Path
import subprocess
import time

if __package__:
    from .kind_check import MULTI, WORKERS, verify, verify_peers
else:
    from kind_check import MULTI, WORKERS, verify, verify_peers

kubectl = MULTI.kubectl
LINKS = Path(__file__).resolve().parents[1] / "lab/split/links.json"


def inventory():
    pods = json.loads(kubectl("get", "pods", "-l", MULTI.selector, "-o", "json"))
    return {
        pod["metadata"]["labels"]["app.kubernetes.io/component"]: pod["spec"][
            "nodeName"
        ]
        for pod in pods["items"]
        # During cleanup another StatefulSet can still be waiting for its PV.
        if pod["spec"].get("nodeName")
    }


def report(nodes):
    links = json.loads(LINKS.read_text())
    if set(nodes) != set(links) or set(nodes.values()) != set(WORKERS):
        raise RuntimeError("Expected all seven roles assigned to three workers")
    edges = [
        (source, target, port)
        for target, ports in links.items()
        for port, link in ports.items()
        for source in link["from"]
    ]
    count = sum(nodes[src] != nodes[dst] for src, dst, _ in edges)
    for node in WORKERS:
        print(node, ", ".join(sorted(role for role in nodes if nodes[role] == node)))
    print(f"{count}/{len(edges)} configured routes cross a worker boundary", flush=True)
    return count == len(edges)


def claims():
    data = json.loads(kubectl("get", "pvc", "-o", "json"))
    bound = {
        c["metadata"]["name"]: (c["metadata"]["uid"], c["spec"]["volumeName"])
        for c in data["items"]
        if c["status"]["phase"] == "Bound"
    }
    expected = {
        "state-" + name + "-0" for name in MULTI.workloads if name != "split-tunnel"
    }
    if set(bound) != expected:
        raise RuntimeError("Expected six bound state claims")
    return bound


def check_recovery(previous, current, changed):
    before, identity, disks = previous
    after, observed, volumes = current
    if identity != observed or disks != volumes:
        raise RuntimeError("Release identity or storage changed")
    if {k for k in before if before[k][0] != after[k][0]} != changed:
        raise RuntimeError("Unexpected pod replacement")
    if any(before[k] != after[k] for k in before.keys() - changed):
        raise RuntimeError("Unexpected peer container restart")


def recovered(previous, changed):
    kubectl(
        "wait",
        "pods",
        "-l",
        MULTI.selector,
        "--for=condition=Ready",
        "--timeout=3m",
        timeout=195,
    )
    current = (*verify(MULTI, reconnect=True), claims())
    check_recovery(previous, current, changed)
    print("PASS identities and claims retained, no peer restarted", flush=True)
    return current


def restart(name):
    kubectl("rollout", "restart", "statefulset/split-" + name)


def await_rollout(name):
    kubectl(
        "rollout", "status", "statefulset/split-" + name, "--timeout=3m", timeout=195
    )


def check_storage_block(previous_uid):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        raw = kubectl(
            "get", "pod", "split-rabbit-0", "--ignore-not-found", "-o", "json"
        )
        if raw:
            pod = json.loads(raw)
            if pod["metadata"]["uid"] != previous_uid:
                if pod["spec"].get("nodeName"):
                    raise RuntimeError("Broker unexpectedly moved with a local claim")
                for condition in pod["status"].get("conditions", []):
                    message = condition.get("message", "").lower()
                    if (
                        condition.get("reason") == "Unschedulable"
                        and "volume" in message
                        and "affinity" in message
                    ):
                        print(
                            "PASS scheduler reported volume affinity conflict for RabbitMQ",
                            flush=True,
                        )
                        return
        time.sleep(2)
    raise RuntimeError("Did not observe the expected storage constraint")


def evacuate(previous, nodes):
    # Restart just these two singletons. No force deletion or cluster-wide drain.
    node = nodes["rabbit"]
    if node != nodes["tunnel"] or node not in WORKERS:
        raise RuntimeError("Start with RabbitMQ and tunnel on the same worker")
    if kubectl("get", "node", node, "-o", "jsonpath={.spec.unschedulable}") == "true":
        raise RuntimeError("Refusing to change an existing cordon")
    print("Cordoning", node, flush=True)
    try:
        try:
            kubectl("cordon", node)
            restart("tunnel")
            await_rollout("tunnel")
            destination = inventory()["tunnel"]
            if destination == node or destination not in WORKERS:
                raise RuntimeError("Tunnel did not move to a second worker")
            print("Tunnel moved to", destination, flush=True)
            previous = recovered(previous, {"split-tunnel"})
            restart("rabbit")
            check_storage_block(previous[0]["split-rabbit"][0])
        finally:
            # The cordon can have succeeded even if its response was lost.
            kubectl("uncordon", node)
        await_rollout("rabbit")
        if inventory()["rabbit"] != node:
            raise RuntimeError("RabbitMQ returned on an unexpected worker")
        previous = recovered(previous, {"split-rabbit"})
    except BaseException as failure:
        try:
            await_rollout("tunnel")
            if inventory()["tunnel"] != node:
                restart("tunnel")
                await_rollout("tunnel")
                if inventory()["tunnel"] != node:
                    raise RuntimeError("Tunnel is still displaced")
        except Exception as cleanup:
            failure.add_note(f"Check the tunnel placement: {cleanup}")
        raise
    restart("tunnel")
    await_rollout("tunnel")
    recovered(previous, {"split-tunnel"})
    if not report(inventory()):
        raise RuntimeError(
            "Expected all links across workers after returning the tunnel"
        )


def docker(*args):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=True, timeout=15
    ).stdout.strip()


def wait_for_evictions(previous, started):
    """Observe the original writers without forcing deletion or detachment."""
    expected = {
        name: previous[0][name][0] for name in ("split-identity", "split-mongo")
    }
    deadline = started + 410
    last = None
    while time.monotonic() < deadline:
        items = json.loads(kubectl("get", "pods", "-o", "json", timeout=12))["items"]
        terminating = set()
        ready = set()
        seen = set()
        for item in items:
            meta = item["metadata"]
            name = meta["name"].removesuffix("-0")
            if name in expected:
                if (
                    meta["uid"] != expected[name]
                    or item["spec"]["nodeName"] != WORKERS[1]
                ):
                    raise RuntimeError(
                        "Writer changed while its worker was unreachable"
                    )
                seen.add(name)
                if meta.get("deletionTimestamp"):
                    terminating.add(name)
            if any(
                c["type"] == "Ready" and c["status"] == "True"
                for c in item["status"].get("conditions", [])
            ):
                ready.add(name)
        if seen != expected.keys():
            raise RuntimeError("Lost a writer while its worker was unreachable")
        if last != (ready, terminating):
            print(
                round(time.monotonic() - started),
                "seconds, ready",
                sorted(ready),
                "terminating",
                sorted(terminating),
                flush=True,
            )
            last = ready, terminating
        if terminating == expected.keys():
            return
        time.sleep(4)
    raise RuntimeError("Did not observe both evictions within the outage budget")


def interrupt(previous, nodes, *, sustained=False):
    node = WORKERS[1]
    if {role for role in nodes if nodes[role] == node} != {"identity", "mongo"}:
        raise RuntimeError("Expected only Identity and MongoDB on worker2")
    fmt = '{{index .Config.Labels "io.x-k8s.kind.cluster"}} {{index .Config.Labels "io.x-k8s.kind.role"}} {{.State.Running}} {{.State.Paused}}'
    if docker("inspect", "-f", fmt, node) != "uos-multi worker true false":
        raise RuntimeError("Expected a running dedicated kind worker")
    # Do not suspend another project's pods, even in this local lab.
    occupants = json.loads(
        kubectl(
            "get",
            "pods",
            "-A",
            "--field-selector",
            "spec.nodeName=" + node,
            "-o",
            "json",
        )
    )
    for item in occupants["items"]:
        meta = item["metadata"]
        if meta["namespace"] == "kube-system" and meta["name"].startswith(
            ("kindnet-", "kube-proxy-")
        ):
            continue
        if meta["namespace"] != MULTI.namespace or meta["name"] not in (
            "split-identity-0",
            "split-mongo-0",
        ):
            raise RuntimeError("Unrelated workload on worker2")
    if (
        kubectl(
            "get",
            "node",
            node,
            "-o",
            'jsonpath={.status.conditions[?(@.type=="Ready")].status}',
        )
        != "True"
    ):
        raise RuntimeError("Expected worker2 to be Ready before the interruption")
    print("Pausing", node, flush=True)
    started = time.monotonic()
    try:
        docker("pause", node)
        kubectl(
            "wait",
            "node/" + node,
            "--for=condition=Ready=Unknown",
            "--timeout=90s",
            timeout=100,
        )
        print(
            "Worker Ready became Unknown after",
            round(time.monotonic() - started),
            "seconds",
            flush=True,
        )
        status = MULTI.execute(
            "core",
            "curl -s --max-time 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:9080/api/v2/info || true",
        )
        if status != "000":
            raise RuntimeError("Expected Identity to be unavailable")
        print("Core lost the direct Identity route", flush=True)
        if sustained:
            wait_for_evictions(previous, started)
    finally:
        if docker("inspect", "-f", "{{.State.Paused}}", node) == "true":
            docker("unpause", node)
    kubectl(
        "wait", "node/" + node, "--for=condition=Ready", "--timeout=2m", timeout=135
    )
    print(
        "Worker Ready again after",
        round(time.monotonic() - started),
        "seconds",
        flush=True,
    )
    changed = set()
    if sustained:
        changed = {"split-identity", "split-mongo"}
        for name in sorted(changed):
            await_rollout(name.removeprefix("split-"))
    recovered(previous, changed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--evacuate",
        action="store_true",
        help="cordon, relocate the tunnel, exercise the local disk constraint and restore placement",
    )
    action.add_argument(
        "--pause",
        action="store_true",
        help="temporarily freeze worker2 until Kubernetes observes missed heartbeats",
    )
    action.add_argument(
        "--sustained",
        action="store_true",
        help="freeze worker2 until both stateful pods enter termination (about six minutes)",
    )
    args = parser.parse_args()
    MULTI.check_nodes()
    previous = (*verify(MULTI), claims())
    verify_peers(MULTI.execute)
    nodes = inventory()
    if not report(nodes):
        raise RuntimeError("The initial placement did not separate every dependency")
    if args.evacuate:
        evacuate(previous, nodes)
    if args.pause or args.sustained:
        interrupt(previous, nodes, sustained=args.sustained)


if __name__ == "__main__":
    main()
