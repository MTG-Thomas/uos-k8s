"""Check the Office-only Backup Circuit path without sending a device frame."""

import argparse
import http.client as http
import ipaddress
import json
import os
import socket
import struct

if __package__:
    from .site_manager_core import binding_ok
else:
    from site_manager_core import binding_ok


HOST = "inform.example.org"
COOKIE = 0x2112A442


def office_mapping(packet, request, office):
    """Validate the entire STUN response and its IPv4 mapping, including TLV padding."""
    if not binding_ok(packet, request):
        return False
    offset = 20
    found = False
    while offset < len(packet):
        kind, size = struct.unpack_from("!HH", packet, offset)
        offset += 4
        end = offset + size
        if end > len(packet):
            return False
        if kind in (0x0001, 0x0020):  # MAPPED-ADDRESS or XOR-MAPPED-ADDRESS
            if size != 8 or packet[offset + 1] != 1:
                return False
            port, address = struct.unpack_from("!HI", packet, offset + 2)
            if kind == 0x0020:
                port ^= COOKIE >> 16
                address ^= COOKIE
            if not port or ipaddress.IPv4Address(address) != office:
                return False
            found = True
        offset = end + (-size % 4)
    return found


def stun(backup, office):
    # UniFi Network's JSTUN requires CHANGE-REQUEST even for a normal reply.
    # Both flags stay clear so the reply uses the same address and port.
    change = struct.pack("!HHI", 0x0003, 4, 0)
    request = struct.pack("!HHI", 1, len(change), COOKIE) + os.urandom(12) + change
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(5)
        sock.connect((str(backup), 3478))
        sock.send(request)
        return office_mapping(sock.recv(65535), request, office)


def inform_filter(backup):
    # Connect to the pinned address. Only the Host header uses the device name.
    conn = http.HTTPConnection(str(backup), 8080, timeout=5)
    try:
        conn.request("POST", "/inform", b"office-check", {
            "Host": f"{HOST}:8080", "Content-Type": "text/plain",
        })
        response = conn.getresponse()
        return response.status == 415 and not response.getheader("Location")
    finally:
        conn.close()


def check(backup, office):
    result = {"dns_matches_backup": False, "inform_filter": None, "stun_office_mapping": None}
    if backup == office or any(not ip.is_global or ip.is_multicast for ip in (backup, office)):
        return result
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(HOST, 8080, type=socket.SOCK_STREAM)}
    except OSError:
        return result
    if addresses != {str(backup)}:
        return result
    result["dns_matches_backup"] = True
    try:
        result["inform_filter"] = inform_filter(backup)
    except (OSError, http.HTTPException):
        result["inform_filter"] = False
    try:
        result["stun_office_mapping"] = stun(backup, office)
    except OSError:
        result["stun_office_mapping"] = False
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-wan", type=ipaddress.IPv4Address, required=True)
    parser.add_argument("--office-wan", type=ipaddress.IPv4Address, required=True)
    args = parser.parse_args()
    results = check(args.backup_wan, args.office_wan)
    print(json.dumps(results))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
