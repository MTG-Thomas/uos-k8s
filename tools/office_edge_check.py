"""Check the two Office pilot Services, ingress policies and local L2 owners."""

import argparse
import ipaddress
import json
import subprocess
import sys

if __package__:
    from . import talos
else:
    import talos


CLASS = "bifrost.example.org/backup-circuit"
WEB = "uos-office-inform"
NETWORK = {
    "app.kubernetes.io/name": "uos-direct",
    "app.kubernetes.io/instance": "split",
    "app.kubernetes.io/component": "network",
}
PILOT = {
    WEB: ("uos-lab-inform", WEB, "10.20.30.240", "TCP", 8080),
    "uos-office-stun": (talos.NS, "uos-office-network", "10.20.30.241", "UDP", 3478),
}


def ingress(name, cidr, port):
    rules = [{"from": [{"ipBlock": {"cidr": cidr}}], "ports": [port]}]
    if name != WEB:
        rules.append(
            {
                "from": [
                    {
                        "namespaceSelector": {
                            "matchLabels": {"kubernetes.io/metadata.name": "uos-lab-inform"}
                        },
                        "podSelector": {"matchLabels": {"app.kubernetes.io/name": WEB}},
                    }
                ],
                "ports": [{"protocol": "TCP", "port": 8080}],
            }
        )
    return rules


def assess(name, peer, service, policy, slices, announcements):
    ns, _, ip, protocol, number = PILOT[name]
    cidr = f"{peer}/32"
    selector = {"app.kubernetes.io/name": WEB} if name == WEB else NETWORK
    spec = service.get("spec", {})
    ports = spec.get("ports", [])
    port = {"protocol": protocol, "port": number}
    assigned = service.get("status", {}).get("loadBalancer", {}).get("ingress", [])
    policy_spec = policy.get("spec", {})
    rules = policy_spec.get("ingress", [])
    expected = ingress(name, cidr, port)
    ready = [
        ep
        for group in slices
        for ep in group.get("endpoints", [])
        if ep.get("conditions", {}).get("ready") is True and not ep["conditions"].get("terminating")
    ]
    nodes = {ep.get("nodeName") for ep in ready}
    pods = [ep.get("targetRef", {}).get("name", "") for ep in ready]
    owners = [
        item["status"].get("node")
        for item in announcements
        if item.get("status", {}).get("serviceName") == name
        and item["status"].get("serviceNamespace") == ns
    ]
    checks = {
        "assignment": len(assigned) == 1 and assigned[0].get("ip") == ip,
        "service": (
            spec.get("type") == "LoadBalancer"
            and spec.get("loadBalancerClass") == CLASS
            and spec.get("externalTrafficPolicy") == "Local"
            and spec.get("allocateLoadBalancerNodePorts") is False
            and spec.get("selector") == selector
            and not spec.get("externalIPs")
            and len(ports) == 1
            and not ports[0].get("nodePort")
            and ports[0].get("targetPort") == number
            and all(ports[0].get(k) == v for k, v in port.items())
        ),
        "source": spec.get("loadBalancerSourceRanges") == [cidr],
        "ingress": (
            policy_spec.get("podSelector") == {"matchLabels": selector}
            and "Ingress" in policy_spec.get("policyTypes", [])
            and len(rules) == len(expected)
            and all(rule in rules for rule in expected)
        ),
        "backends": (
            all(nodes)
            and len(nodes) == len(set(pods)) == len(ready)
            and all(ep.get("targetRef", {}).get("kind") == "Pod" for ep in ready)
            and (
                len(pods) == 2 and all(p.startswith(WEB + "-") for p in pods)
                if name == WEB
                else pods == ["split-network-0"]
            )
        ),
        "local_owner": len(owners) == 1 and bool(owners[0]) and owners[0] in nodes,
    }
    return {"checks": checks, "owners": owners, "ready_nodes": sorted(n for n in nodes if n)}


def collect(peer):
    talos.require(
        talos.get("namespace", "kube-system")["metadata"]["uid"] == talos.SYSTEM_UID,
        "Wrong cluster",
    )
    announcements = talos.get("servicel2statuses.metallb.io", "-n", "metallb-system")["items"]
    report = {}
    for name, (ns, policy, *_) in PILOT.items():
        service = talos.get("service", name, "-n", ns)
        security = talos.get("networkpolicy", policy, "-n", ns)
        slices = talos.get("endpointslices", "-n", ns, "-l", f"kubernetes.io/service-name={name}")
        report[name] = assess(name, peer, service, security, slices["items"], announcements)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--lan-test", action="store_true", help="Expect only the Backup Circuit test host"
    )
    source.add_argument("--office-wan", type=ipaddress.IPv4Address)
    args = parser.parse_args()
    peer = args.office_wan
    if args.lan_test:
        peer = ipaddress.IPv4Address("10.20.30.128")
    elif not peer.is_global or peer.is_multicast:
        parser.error("expected the public Office WAN IPv4 address")
    report = collect(peer)
    print(json.dumps(report, sort_keys=True))
    return 0 if all(all(row["checks"].values()) for row in report.values()) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print(
            "Office edge check incomplete. Verify cluster, release and read access.",
            file=sys.stderr,
        )
        sys.exit(2)
