"""Bounded Site Manager observations. Sent to the pinned Core pod by site_manager_check."""

import datetime as dt
import json
import os
import re
import socket
import struct
import subprocess
from pathlib import Path


# Names from UOS 6.0.24 and the active Site Manager overlay. No caller-selected URLs.
HOSTS = {
    "internet": "ui.com",
    "catalog": "static.ui.com",
    "login": "sso.ui.com",
    "cloud_access": "cloudaccess.svc.ui.com",
    "credentials": "c3sdnuexugkg7e.credentials.iot.us-west-2.amazonaws.com",
    "broker": "nca-iot-us-west-2.svc.ui.com",
    "broker_target": "a1ewuiz2p7wdvw-ats.iot.us-west-2.amazonaws.com",
    "stun": "stun.cloudflare.com",
    "turn": "turn.cloudflare.com",
}
LOGS = Path("/data/unifi-core/logs")
TAIL = 2 * 1024 * 1024


def resolve(host):
    try:
        return sorted({r[4][0] for r in socket.getaddrinfo(host, None, socket.AF_INET)})
    except OSError:
        return []


def broker_established():
    # Count only established remote MQTT connections. Never print local sockets.
    for name in ("tcp", "tcp6"):
        path = Path("/proc/net") / name
        if path.exists():
            for line in path.read_text().splitlines()[1:]:
                fields = line.split()
                if fields[3] == "01" and int(fields[2].split(":")[1], 16) == 8883:
                    return True
    return False


def core_status():
    try:
        # Like the chart's readiness probe, only the pod's own loopback nginx.
        body = subprocess.check_output(
            [
                "curl",
                "-kfsS",
                "--noproxy",
                "*",
                "--max-time",
                "3",
                "https://127.0.0.1/api/system",
            ],
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        obj = json.loads(body)
        value = obj.get("hasInternet")
        return {
            "https_system": bool(obj),
            "core_online": value if type(value) is bool else None,
        }
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return {"https_system": False, "core_online": None}


def binding_ok(packet, request):
    # RFC 8489 Binding success, matching cookie and transaction ID.
    if len(packet) < 20:
        return False
    kind, length = struct.unpack("!HH", packet[:4])
    return (
        kind == 0x0101
        and length == len(packet) - 20
        and length % 4 == 0
        and packet[4:20] == request[4:20]
    )


def transport_checks(pins, dns):
    results = {"stun_binding": None, "turn_tcp": None}
    if not pins or any(dns[key] != [pins[key]] for key in ("stun", "turn")):
        return results
    request = struct.pack("!HHI", 1, 0, 0x2112A442) + os.urandom(12)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(4)
            sock.connect((pins["stun"], 3478))
            sock.send(request)
            results["stun_binding"] = binding_ok(sock.recv(2048), request)
    except OSError:
        results["stun_binding"] = False
    try:
        with socket.create_connection((pins["turn"], 3478), timeout=4):
            results["turn_tcp"] = True
    except OSError:
        results["turn_tcp"] = False
    return results


def recent(path, patterns, now, window):
    """Return only counters. Missing or unrecognized logs must not imply zero events."""
    try:
        with path.open("rb") as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - TAIL))
            truncated = log.tell() > 0
            lines = log.read(TAIL).decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    counts = dict.fromkeys(patterns, 0)
    earliest = None
    for line in lines:
        match = re.match(
            r"^\[?(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?)",
            line,
        )
        if not match:
            continue
        try:
            stamp = dt.datetime.fromisoformat(match[1].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        earliest = stamp if earliest is None else min(earliest, stamp)
        if 0 <= (now - stamp).total_seconds() <= window:
            for key, pattern in patterns.items():
                if re.search(pattern, line, re.I):
                    counts[key] += 1
    if earliest is None:
        return None
    return {
        **counts,
        "partial": truncated and (now - earliest).total_seconds() < window,
    }


def collect(pins, window):
    dns = {key: resolve(host) for key, host in HOSTS.items()}
    checks = transport_checks(pins, dns)
    now = dt.datetime.now(dt.timezone.utc)
    return {
        "dns": dns,
        "checks": {
            **checks,
            # The split launcher opens this local file only after pre-start returns.
            "launcher_started": Path("/tmp/core.log").exists(),
            "broker_connected": broker_established(),
            **core_status(),
        },
        "cloud": recent(
            LOGS / "cloud.log",
            {
                "offer_lines": r"\breceived offer\b",
                "answer_lines": r"\bsending answer\b",
                "channel_timeouts": r"request.*timeout.*channel",
            },
            now,
            window,
        ),
        "ice": recent(
            LOGS / "webrtc_addon.log",
            {
                "binding_timeouts": r"stun_port\.cc.*binding request timed out",
                "ice_failures": r"\bCONNECTION[ _]FAILED\b",
                "ice_connections": r"\bCONNECTION[ _]CONNECTED\b",
            },
            now,
            window,
        ),
    }
