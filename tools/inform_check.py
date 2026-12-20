"""Check the public inform Worker without sending a binary device frame."""

import argparse
import http.client as http
import json
import sys


HOST = "inform-pilot.example.org"
# Reject a synthetic text body at the correct endpoint. Every other HTTP
# request should still be redirected. Never follow a redirect or send cookies.
CASES = {
    "inform": (8080, "POST", "/inform"),
    "method": (8080, "GET", "/inform"),
    "query": (8080, "POST", "/inform?check=1"),
    "empty_query": (8080, "POST", "/inform?"),
    "escaped": (8080, "POST", "/%69nform"),
    "trailing_slash": (8080, "POST", "/inform/"),
    "path": (8080, "POST", "/other"),
    "port": (80, "POST", "/inform"),
    "alternate_port": (8880, "POST", "/inform"),
    "https": (443, "POST", "/inform"),
}
ZONE = {
    "helpdesk_home": (
        "helpdesk.example.org", "/", "https://helpdesk-portal.example.org/portal/home"
    ),
    "helpdesk_query": (
        "helpdesk.example.org", "/help?test=1", "https://helpdesk-portal.example.org/help?test=1"
    ),
    "console": ("unifi.example.org", "/", "https://unifi.example.org/"),
    "api": ("unifi-api.example.org", "/", "https://unifi-api.example.org/"),
    "bifrost": ("bifrost.example.org", "/", "https://bifrost.example.org/"),
}


def request(port, method, path, *, host=HOST):
    client = http.HTTPSConnection if port == 443 else http.HTTPConnection
    connection = client(host, port=port, timeout=8)
    try:
        body = b"inform-check" if method == "POST" else None
        connection.request(method, path, body, {"Content-Type": "text/plain"})
        reply = connection.getresponse()
        return (
            reply.status,
            reply.getheader("Location"),
            reply.getheader("Cache-Control", ""),
        )
    finally:
        connection.close()


def collect(send=request, *, zone=False):
    results = {}
    for name, (port, method, path) in CASES.items():
        try:
            status, target, cache = send(port, method, path)
        except (OSError, http.HTTPException):
            results[name] = {"ok": False, "reason": "connection_failed"}
            continue
        if name in ("inform", "https"):
            expected = 415 if name == "inform" else 404
            ok = status == expected and not target and "no-store" in cache.lower()
        else:
            ok = status == 301 and target == f"https://{HOST}{path}"
        results[name] = {"status": status, "ok": ok}
        if name == "inform" and 300 <= status < 400:
            results[name]["reason"] = "device_post_redirected"
    if zone:
        for name, (host, path, expected) in ZONE.items():
            try:
                status, target, _ = send(80, "GET", path, host=host)
            except (OSError, http.HTTPException):
                results[name] = {"ok": False, "reason": "connection_failed"}
                continue
            results[name] = {"status": status, "ok": status == 301 and target == expected}
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--zone", action="store_true", help="Also verify the helpdesk, console, API and Bifrost redirects"
    )
    checks = collect(zone=parser.parse_args().zone)
    print(json.dumps(checks, indent=2))
    sys.exit(0 if all(item["ok"] for item in checks.values()) else 1)
