"""Check the optional Site Manager path on the enrolled, split Talos lab."""

import argparse
import datetime as dt
import ipaddress
import json
from pathlib import Path
import subprocess
import sys

if __package__:
    from . import site_manager_core as probe, talos, talos_check
else:
    import site_manager_core as probe
    import talos
    import talos_check


LABELS = {
    "app.kubernetes.io/name": "uos-direct",
    "app.kubernetes.io/instance": "split",
    "app.kubernetes.io/component": "core",
}
CORE = "split-core-0"
RELAY = "uos-site-manager-relay"
CLOUD = "uos-site-manager-core"


def destinations(policy):
    """Accept only the per-address egress shape used by the reviewed overlay."""
    spec = policy.get("spec", {})
    if (
        spec.get("podSelector") != {"matchLabels": LABELS}
        or spec.get("policyTypes") != ["Egress"]
        or spec.get("ingress")
    ):
        return set()
    result = set()
    for rule in spec.get("egress", []):
        if not rule.get("to") or not rule.get("ports"):
            return set()
        for peer in rule["to"]:
            cidr = peer.get("ipBlock", {}).get("cidr", "")
            if peer != {"ipBlock": {"cidr": cidr}} or not cidr.endswith("/32"):
                return set()
            address = ipaddress.IPv4Interface(cidr).ip
            if not address.is_global or address.is_multicast or address.is_reserved:
                return set()
            for port in rule["ports"]:
                if set(port) != {"protocol", "port"}:
                    return set()
                result.add((str(address), port["protocol"], port["port"]))
    return result


def relay_pins(routes):
    udp = {ip for ip, protocol, port in routes if (protocol, port) == ("UDP", 3478)}
    tcp = {ip for ip, protocol, port in routes if (protocol, port) == ("TCP", 3478)}
    if len(routes) != 3 or len(udp) != 2 or len(tcp) != 1 or not tcp < udp:
        return None
    return {"stun": (udp - tcp).pop(), "turn": tcp.pop()}


def pod_state(pod):
    if not pod:
        return "missing"
    if pod["metadata"].get("deletionTimestamp"):
        return "terminating"
    status = pod.get("status", {})
    for init in status.get("initContainerStatuses", []):
        if init.get("state", {}).get("terminated", {}).get("exitCode") != 0:
            return "initializing"
    if any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in status.get("conditions", [])
    ):
        return "ready"
    return "unready"


def sample_core(pins, window):
    # Log contents are reduced to bounded counters in Core, never here.
    code = Path(probe.__file__).read_text(encoding="utf-8")
    code += f"\nprint(json.dumps(collect({pins!r}, {window:d})))"
    return json.loads(
        talos.kube(
            "-n",
            talos.NS,
            "exec",
            CORE,
            "-c",
            "core",
            "--",
            "python3",
            "-I",
            "-B",
            "-c",
            code,
            timeout=45,
        )
    )


def collect(active=False, minutes=15, get=talos.get, sample=sample_core):
    talos.require(1 <= minutes <= 120, "Expected 1 to 120 minutes")
    talos.require(
        get("namespace", "kube-system")["metadata"]["uid"] == talos.SYSTEM_UID,
        "Wrong cluster",
    )
    pods = {p["metadata"]["name"]: p for p in get("pods", "-n", talos.NS)["items"]}
    roles = {
        role: pod_state(pods.get(f"split-{role}-0"))
        for role in sorted(talos_check.ROLES)
    }
    policies = {
        p["metadata"]["name"]: p for p in get("networkpolicy", "-n", talos.NS)["items"]
    }
    pins = relay_pins(destinations(policies.get(RELAY, {})))
    cloud = destinations(policies.get(CLOUD, {}))
    checks = {
        "pods_ready": all(state == "ready" for state in roles.values()),
        "relay_policy": bool(pins),
        "cloud_policy": bool(cloud),
    }
    report = {
        "time_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "pods": roles,
        "checks": checks,
        "dns_gaps": {},
        "events": {},
        "window_seconds": minutes * 60,
        "active_requested": active,
    }
    if roles["core"] not in {"ready", "unready"}:
        return report
    core = pods[CORE]
    statuses = core["status"].get("containerStatuses", [])
    if len(statuses) != 1 or "running" not in statuses[0]["state"]:
        return report
    containers = core["spec"]["containers"]
    talos.require(
        LABELS.items() <= core["metadata"]["labels"].items()
        and len(containers) == 1
        and containers[0]["name"] == "core"
        and containers[0]["image"]
        == talos_check.REPO + "@" + talos_check.check.PIN["manifest"],
        "Unexpected Core identity",
    )
    data = sample(pins if active and checks["pods_ready"] else None, minutes * 60)
    after = get("pod", CORE, "-n", talos.NS)
    talos.require(
        after["metadata"]["uid"] == core["metadata"]["uid"]
        and pod_state(after) == roles["core"]
        and after["status"]["containerStatuses"][0]["containerID"]
        == statuses[0]["containerID"],
        "Core changed during observation",
    )
    checks.update(data["checks"])
    dns = data["dns"]
    checks["relay_dns"] = (
        None if not pins else all(dns[key] == [ip] for key, ip in pins.items())
    )
    for key in probe.HOSTS.keys() - {"stun", "turn"}:
        port = 8883 if key in {"broker", "broker_target"} else 443
        total = len(dns[key])
        covered = sum((ip, "TCP", port) in cloud for ip in dns[key])
        if not total or covered != total:
            report["dns_gaps"][key] = {"permitted": covered, "resolved": total}
    report["events"] = {"cloud": data["cloud"], "ice": data["ice"]}
    return report


def metrics(report):
    yield f"uos_site_manager_sample_seconds {int(dt.datetime.fromisoformat(report['time_utc']).timestamp())}"
    yield f"uos_site_manager_window_seconds {report['window_seconds']}"
    for key, state in report["pods"].items():
        yield f'uos_site_manager_pod_ready{{role="{key}"}} {int(state == "ready")}'
    for key, value in report["checks"].items():
        if value is not None:
            yield f'uos_site_manager_check_ok{{check="{key}"}} {int(value)}'
    if report["events"]:
        yield f"uos_site_manager_dns_gaps {len(report['dns_gaps'])}"
    for log, counts in report["events"].items():
        yield f'uos_site_manager_log_readable{{log="{log}"}} {int(counts is not None)}'
        if counts is not None:
            yield f'uos_site_manager_log_truncated{{log="{log}"}} {int(counts.get("partial", False))}'
        for name, count in (counts or {}).items():
            if name != "partial":
                yield f'uos_site_manager_recent_events{{event="{name}"}} {count}'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Check STUN binding and TURN TCP reachability after policy and DNS validation.",
    )
    parser.add_argument(
        "--prometheus", action="store_true", help="Emit text format instead of JSON."
    )
    parser.add_argument(
        "--minutes", type=int, default=15, help="Log window, 1 to 120 minutes."
    )
    args = parser.parse_args()
    report = collect(args.probe, args.minutes)
    if args.prometheus:
        print(*metrics(report), sep="\n")
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
    checks = report["checks"]
    if False in checks.values() or (
        args.probe and not (checks.get("stun_binding") and checks.get("turn_tcp"))
    ):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print(
            "Site Manager check incomplete. Verify cluster, Core revision and operator access.",
            file=sys.stderr,
        )
        sys.exit(2)
