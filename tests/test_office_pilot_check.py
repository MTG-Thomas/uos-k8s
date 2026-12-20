import ipaddress
import json
import struct
import unittest
from unittest.mock import patch

from tools import office_pilot_check as edge


OFFICE = ipaddress.IPv4Address("1.1.1.1")
BACKUP = ipaddress.IPv4Address("8.8.8.8")
REQUEST = bytes.fromhex("0001 0008 2112a442") + bytes(range(12)) + bytes.fromhex("0003 0004 00000000")


def reply(payload):
    return struct.pack("!HH", 0x0101, len(payload)) + REQUEST[4:20] + payload


def mapped(xor=True, port=50000, addr=OFFICE):
    mask = edge.COOKIE if xor else 0
    return struct.pack("!HHHHI", 32 if xor else 1, 8, 1, port ^ (mask >> 16), int(addr) ^ mask)


class PilotTests(unittest.TestCase):
    def test_padded_optional_attribute_and_mapping(self):
        padding = bytes.fromhex("8022000141000000")
        for xor in (True, False):
            self.assertTrue(edge.office_mapping(reply(padding + mapped(xor)), REQUEST, OFFICE))

    def test_wrong_peer_malformed_missing_or_conflicting_addresses(self):
        for data in (
            b"", reply(b""), reply(mapped(port=0)), reply(mapped(addr=BACKUP)),
            reply(mapped() + mapped(False, addr=BACKUP)), reply(mapped()[:-4]),
            reply(mapped() + bytes.fromhex("80220005")), b"\x01\x11" + reply(mapped())[2:],
            reply(mapped())[:8] + b"x" * 12 + mapped(),
        ):
            with self.subTest(data=data):
                self.assertFalse(edge.office_mapping(data, REQUEST, OFFICE))

    @patch.object(edge, "stun")
    @patch.object(edge, "inform_filter")
    @patch.object(edge.socket, "getaddrinfo")
    def test_no_traffic_unless_only_backup_resolves(self, resolve, inform, stun):
        for answers in ([], [OFFICE], [BACKUP, OFFICE], [BACKUP, "::1"]):
            resolve.return_value = [(None, None, None, None, (str(ip), 8080)) for ip in answers]
            self.assertFalse(edge.check(BACKUP, OFFICE)["dns_matches_backup"])
        resolve.side_effect = OSError
        self.assertFalse(edge.check(BACKUP, OFFICE)["dns_matches_backup"])
        self.assertFalse(edge.check(OFFICE, OFFICE)["dns_matches_backup"])
        self.assertFalse(edge.check(ipaddress.IPv4Address("127.0.0.1"), OFFICE)["dns_matches_backup"])
        inform.assert_not_called()
        stun.assert_not_called()

    @patch.object(edge.socket, "getaddrinfo", return_value=[(None, None, None, None, (str(BACKUP), 8080))])
    @patch.object(edge.socket, "socket")
    @patch.object(edge.http, "HTTPConnection")
    @patch.object(edge.os, "urandom", return_value=REQUEST[8:20])
    def test_exact_ports_no_real_frame_and_independent_failures(self, random, client, udp, dns):
        conn = client.return_value
        response = conn.getresponse.return_value
        response.status = 415
        response.getheader.return_value = None
        sock = udp.return_value.__enter__.return_value
        sock.recv.return_value = reply(mapped())
        result = edge.check(BACKUP, OFFICE)
        self.assertTrue(all(result.values()))
        for ip in (OFFICE, BACKUP):
            self.assertNotIn(str(ip), json.dumps(result))
        client.assert_called_once_with(str(BACKUP), 8080, timeout=5)
        conn.request.assert_called_once_with("POST", "/inform", b"office-check", {
            "Host": "inform.example.org:8080", "Content-Type": "text/plain",
        })
        sock.connect.assert_called_once_with((str(BACKUP), 3478))
        random.assert_called_once_with(12)
        sock.send.assert_called_once_with(REQUEST)
        conn.request.side_effect = TimeoutError
        self.assertEqual(edge.check(BACKUP, OFFICE), {
            "dns_matches_backup": True, "inform_filter": False, "stun_office_mapping": True,
        })
        conn.request.side_effect = None
        sock.recv.side_effect = TimeoutError
        self.assertEqual(edge.check(BACKUP, OFFICE), {
            "dns_matches_backup": True, "inform_filter": True, "stun_office_mapping": False,
        })
