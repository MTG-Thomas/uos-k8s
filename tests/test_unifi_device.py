import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest

try:
    import cryptography  # noqa: F401
except ImportError:  # pragma: no cover
    cryptography = None

from tools import unifi_device as emu

MAC = "02:4d:54:47:00:02"
AUTHKEY = "00112233445566778899aabbccddeeff"


class FakeController:
    """Answers informs the way UniFi Network does: 404 until adopted, then setparam, then noop."""

    def __init__(self):
        self.adopt = False
        self.requests = []
        self.cfgversion = "abc123"

    def __call__(self, packet):
        flags = struct.unpack_from(">H", packet, 14)[0]
        key = AUTHKEY if flags & emu.GCM else emu.DEFAULT_KEY
        message = emu.decode(packet, key)
        self.requests.append((flags, message))
        if not self.adopt:
            return 404, b""
        if message["default"]:
            mgmt = (f"capability=notif\ncfgversion={self.cfgversion}\nauthkey={AUTHKEY}\n"
                    "use_aes_gcm=true\nstun_url=stun://inform.example.test:3478/\n")
            reply = {"_type": "setparam", "mgmt_cfg": mgmt, "system_cfg": "wpa_psk=hunter2\n"}
            return 200, emu.encode(reply, MAC, emu.DEFAULT_KEY, gcm=False)
        return 200, emu.encode({"_type": "noop", "interval": 15}, MAC, AUTHKEY, gcm=True)


@unittest.skipIf(cryptography is None, "cryptography is not installed")
class CodecTests(unittest.TestCase):
    def test_cbc_and_gcm_round_trip(self):
        message = {"hello": "world", "n": list(range(50))}
        for gcm in (False, True):
            packet = emu.encode(message, MAC, AUTHKEY, gcm)
            self.assertEqual(packet[:4], b"TNBU")
            self.assertEqual(packet[8:14], bytes.fromhex("024d54470002"))
            self.assertEqual(emu.decode(packet, AUTHKEY), message)
            with self.assertRaises(Exception):
                emu.decode(packet, emu.DEFAULT_KEY)

    def test_gcm_authenticates_the_header(self):
        packet = bytearray(emu.encode({"a": 1}, MAC, AUTHKEY, gcm=True))
        packet[9] ^= 1  # MAC byte inside the additional data
        with self.assertRaises(Exception):
            emu.decode(bytes(packet), AUTHKEY)

    def test_rejects_bad_magic_and_truncation(self):
        packet = emu.encode({"a": 1}, MAC, AUTHKEY, gcm=False)
        with self.assertRaises(ValueError):
            emu.decode(b"XXXX" + packet[4:], AUTHKEY)
        with self.assertRaises(ValueError):
            emu.decode(packet[:-1], AUTHKEY)

    def test_snappy_literal_and_copy(self):
        block = bytes([12, 0x08]) + b"abc" + bytes([0x15, 0x03])
        self.assertEqual(emu.snappy_decompress(block), b"abcabcabcabc")
        with self.assertRaises(ValueError):
            emu.snappy_decompress(bytes([4, 0x15, 0x09]))


@unittest.skipIf(cryptography is None, "cryptography is not installed")
class AdoptionTests(unittest.TestCase):
    def make(self, kind="ap", state_path=None):
        lines = []
        device = emu.Device(emu.PROFILES[kind], MAC, "http://inform.example.test:8080/inform",
                            "192.0.2.20", emu.State(), state_path, emit=lines.append)
        controller = FakeController()
        device.post = controller
        device._inform_ip = lambda: "198.51.100.7"
        return device, controller, lines

    def test_pending_then_adopted_then_provisioned(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            device, controller, lines = self.make(state_path=path)
            self.assertEqual(device.inform()["event"], "pending")
            controller.adopt = True
            adopted = device.inform()
            self.assertEqual(adopted["event"], "adopted")
            self.assertEqual(adopted["cfgversion"], "abc123")
            self.assertTrue(adopted["gcm"])
            noop = device.inform()
            self.assertEqual((noop["event"], noop["interval"]), ("noop", 15))

            flags, last = controller.requests[-1]
            self.assertTrue(flags & emu.GCM)
            self.assertFalse(last["default"])
            self.assertEqual(last["cfgversion"], "abc123")
            self.assertEqual(last["inform_ip"], "198.51.100.7")

            first_flags, first = controller.requests[0]
            self.assertFalse(first_flags & emu.GCM)
            self.assertTrue(first["default"])
            self.assertNotIn("cfgversion", first)

            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["authkey"], AUTHKEY)
            self.assertEqual(saved["mgmt"]["authkey"], "<redacted>")
            if os.name == "posix":
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            for line in lines:
                self.assertNotIn(AUTHKEY, line)
                self.assertNotIn("hunter2", line)

            resumed = emu.Device(emu.PROFILES["ap"], MAC, "http://inform.example.test:8080/inform",
                                 "192.0.2.20", emu.State.load(path), path, emit=lines.append)
            self.assertTrue(resumed.state.adopted)
            self.assertEqual(resumed.key(), AUTHKEY)

    def test_switch_reports_ports_and_poe(self):
        device, _, _ = self.make(kind="switch")
        message = device.payload()
        self.assertEqual(message["model"], "USL8LP")
        self.assertEqual(len(message["port_table"]), 8)
        self.assertTrue(message["port_table"][0]["is_uplink"])
        self.assertTrue(message["port_table"][1]["port_poe"])
        self.assertNotIn("port_poe", message["port_table"][7])
        self.assertNotIn("radio_table", message)

    def test_ap_reports_two_radios(self):
        device, _, _ = self.make()
        self.assertEqual([r["radio"] for r in device.payload()["radio_table"]], ["ng", "na"])

    def test_setdefault_returns_to_factory_state(self):
        device, controller, _ = self.make()
        controller.adopt = True
        device.inform()
        self.assertTrue(device.state.adopted)
        event = device.handle({"_type": "setdefault"})
        self.assertEqual(event["event"], "setdefault")
        self.assertFalse(device.state.adopted)
        self.assertEqual(device.key(), emu.DEFAULT_KEY)

    def test_moves_to_a_pushed_inform_url(self):
        device, _, _ = self.make()
        device.handle({"_type": "setparam", "mgmt_cfg": f"authkey={AUTHKEY}\ninform_url=http://new:8080/inform\n"})
        self.assertEqual(device.url, "http://new:8080/inform")

    def test_http_error_and_wrong_key_are_reported(self):
        device, _, _ = self.make()
        device.post = lambda packet: (502, b"")
        self.assertEqual(device.inform()["event"], "http_error")
        device.post = lambda packet: (200, emu.encode({"_type": "noop"}, MAC, AUTHKEY, gcm=False))
        self.assertEqual(device.inform()["event"], "undecodable_reply")

    def test_cli_rejects_universal_mac(self):
        with self.assertRaises(SystemExit):
            emu.main(["--kind", "ap", "--mac", "00:11:22:33:44:55", "--url", "http://x/inform", "--count", "0"])


class StunTests(unittest.TestCase):
    def test_binding_returns_xor_mapped_address(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        seen = {}

        def answer():
            request, peer = server.recvfrom(2048)
            seen["request"] = request
            port = peer[1] ^ (emu.COOKIE >> 16)
            addr = struct.unpack("!I", socket.inet_aton("203.0.113.9"))[0] ^ emu.COOKIE
            attr = struct.pack("!HHBBHI", 0x0020, 8, 0, 1, port, addr)
            server.sendto(struct.pack("!HHI", 0x0101, len(attr), emu.COOKIE) + request[8:20] + attr, peer)

        thread = threading.Thread(target=answer)
        thread.start()
        try:
            address, _ = emu.stun_binding("127.0.0.1", server.getsockname()[1], timeout=2)
        finally:
            thread.join()
            server.close()
        self.assertEqual(address, "203.0.113.9")
        self.assertEqual(seen["request"][20:], struct.pack("!HHI", 0x0003, 4, 0))

    def test_push_ends_the_wait_on_the_mapped_socket(self):
        events = []
        device = emu.Device(emu.PROFILES["ap"], MAC, "http://127.0.0.1:1/inform", "192.0.2.10",
                            emu.State(adopted=True), emit=events.append)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
            server.bind(("127.0.0.1", 0))
            device.state.stun_url = f"stun://127.0.0.1:{server.getsockname()[1]}/"

            def answer():
                request, peer = server.recvfrom(2048)
                attr = struct.pack("!HHBBH4s", 1, 8, 0, 1, peer[1], socket.inet_aton(peer[0]))
                server.sendto(struct.pack("!HH", 0x0101, len(attr)) + request[4:20] + attr, peer)
                server.sendto(emu.PUSH + bytes(18), peer)

            thread = threading.Thread(target=answer)
            thread.start()
            device.stun()
            thread.join()
            started = time.monotonic()
            device.wait(20)
        self.addCleanup(device.udp.close)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(json.loads(events[-1])["event"], "push")
        body = device.payload()
        self.assertEqual((body["connect_request_ip"], body["connect_request_port"]),
                         ("127.0.0.1", str(device.udp.getsockname()[1])))


if __name__ == "__main__":
    unittest.main()
