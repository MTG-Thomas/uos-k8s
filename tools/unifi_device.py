"""Emulate a UniFi access point or switch over the inform protocol.

The emulator sends what an unadopted device sends, accepts the authkey the
controller issues on adoption, keeps informing with it and reports the
configuration version it was given. It exercises adoption, provisioning,
heartbeats and STUN through a real network path without hardware. It does not
apply any configuration, run a radio or forward frames.

Requires the ``cryptography`` package for AES. Everything else is stdlib.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import socket
import struct
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from urllib.parse import urlsplit

DEFAULT_KEY = "ba86f2bbe107c7c57eb5f2690775c712"  # MD5("ubnt"), shared by every unadopted device
MAGIC = b"TNBU"
PUSH = b"\x88\x88"  # STUN message type of Network's "inform now" packet
HEADER = struct.Struct(">4sI6sH16sII")  # magic, packet version, MAC, flags, IV, payload version, length
ENCRYPTED, ZLIB, SNAPPY, GCM = 0x01, 0x02, 0x04, 0x08
SECRET_HINTS = ("key", "pass", "secret", "token", "psk", "x_")
COOKIE = 0x2112A442


def _aes():
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:  # pragma: no cover - depends on the host
        sys.exit("Install the cryptography package to run the emulator.")
    return Cipher, algorithms, modes, AESGCM


def mac_bytes(mac: str) -> bytes:
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError(f"Invalid MAC {mac!r}")
    return raw


def encode(message: dict, mac: str, key: str, gcm: bool, iv: bytes | None = None) -> bytes:
    """Build one inform packet: zlib-compressed JSON, AES-CBC or AES-GCM."""
    Cipher, algorithms, modes, AESGCM = _aes()
    iv = iv or os.urandom(16)
    body = zlib.compress(json.dumps(message, separators=(",", ":")).encode())
    flags = ENCRYPTED | ZLIB | (GCM if gcm else 0)
    secret = bytes.fromhex(key)
    if gcm:
        header = HEADER.pack(MAGIC, 1, mac_bytes(mac), flags, iv, 1, len(body) + 16)
        return header + AESGCM(secret).encrypt(iv, body, header)
    pad = 16 - len(body) % 16
    body += bytes([pad]) * pad
    encryptor = Cipher(algorithms.AES(secret), modes.CBC(iv)).encryptor()
    payload = encryptor.update(body) + encryptor.finalize()
    return HEADER.pack(MAGIC, 1, mac_bytes(mac), flags, iv, 1, len(payload)) + payload


def decode(packet: bytes, key: str) -> dict:
    """Decrypt and decompress one inform packet in either direction."""
    Cipher, algorithms, modes, AESGCM = _aes()
    if len(packet) < HEADER.size:
        raise ValueError("Short inform packet")
    magic, _, _, flags, iv, _, length = HEADER.unpack_from(packet)
    if magic != MAGIC:
        raise ValueError("Missing TNBU magic")
    payload = packet[HEADER.size:HEADER.size + length]
    if len(payload) != length:
        raise ValueError("Truncated inform payload")
    secret = bytes.fromhex(key)
    if flags & ENCRYPTED and flags & GCM:
        payload = AESGCM(secret).decrypt(iv, payload, packet[:HEADER.size])
    elif flags & ENCRYPTED:
        decryptor = Cipher(algorithms.AES(secret), modes.CBC(iv)).decryptor()
        payload = decryptor.update(payload) + decryptor.finalize()
        pad = payload[-1] if payload else 0
        if not 1 <= pad <= 16 or payload[-pad:] != bytes([pad]) * pad:
            raise ValueError("Bad CBC padding: wrong key?")
        payload = payload[:-pad]
    if flags & SNAPPY:
        payload = snappy_decompress(payload)
    elif flags & ZLIB:
        payload = zlib.decompress(payload)
    return json.loads(payload)


def snappy_decompress(data: bytes) -> bytes:
    """Decode a raw snappy block (the controller may compress replies this way)."""
    size = shift = pos = 0
    while True:
        byte = data[pos]
        pos += 1
        size |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            break
    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:
            length = tag >> 2
            if length >= 60:
                extra = length - 59
                length = int.from_bytes(data[pos:pos + extra], "little")
                pos += extra
            length += 1
            out += data[pos:pos + length]
            pos += length
            continue
        if kind == 1:
            length, offset = ((tag >> 2) & 7) + 4, ((tag >> 5) << 8) | data[pos]
            pos += 1
        elif kind == 2:
            length, offset = (tag >> 2) + 1, int.from_bytes(data[pos:pos + 2], "little")
            pos += 2
        else:
            length, offset = (tag >> 2) + 1, int.from_bytes(data[pos:pos + 4], "little")
            pos += 4
        if not 0 < offset <= len(out):
            raise ValueError("Bad snappy copy offset")
        for _ in range(length):
            out.append(out[-offset])
    if len(out) != size:
        raise ValueError("Snappy length mismatch")
    return bytes(out)


def parse_mgmt_cfg(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def redact(mapping: dict[str, str]) -> dict[str, str]:
    return {k: "<redacted>" if any(h in k.lower() for h in SECRET_HINTS) else v for k, v in mapping.items()}


def stun_binding(host: str, port: int = 3478, timeout: float = 5,
                 sock: socket.socket | None = None) -> tuple[str, int]:
    """Send one binding request and return the mapped IPv4 address and port.

    UniFi Network's STUN server ignores a request without CHANGE-REQUEST,
    so this always sends one with both flags clear, as devices do.
    """
    tid = os.urandom(12)
    change = struct.pack("!HHI", 0x0003, 4, 0)
    request = struct.pack("!HHI", 1, len(change), COOKIE) + tid + change
    with contextlib.nullcontext(sock) if sock else socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.connect((host, port))
        sock.send(request)
        reply = sock.recv(2048)
        while reply[:2] == PUSH:  # one may arrive first
            reply = sock.recv(2048)
    kind, length, cookie = struct.unpack_from("!HHI", reply)
    if kind != 0x0101 or cookie != COOKIE or reply[8:20] != tid:
        raise ValueError("Unexpected STUN reply")
    pos, end = 20, 20 + length
    while pos + 4 <= end:
        attr, size = struct.unpack_from("!HH", reply, pos)
        value = reply[pos + 4:pos + 4 + size]
        if attr in (0x0001, 0x0020) and size == 8 and value[1] == 1:
            mapped_port, addr = struct.unpack_from("!HI", value, 2)
            if attr == 0x0020:
                mapped_port ^= COOKIE >> 16
                addr ^= COOKIE
            return socket.inet_ntoa(struct.pack("!I", addr)), mapped_port
        pos += 4 + size + (-size % 4)
    raise ValueError("STUN reply without a mapped address")


@dataclass
class Profile:
    kind: str
    model: str
    display: str
    version: str
    ports: int
    poe_ports: tuple[int, ...] = ()
    radios: tuple[str, ...] = ()


PROFILES = {
    "ap": Profile("uap", "UAL6", "U6 Lite", "6.6.77.15402", 1, radios=("ng", "na")),
    "switch": Profile("usw", "USL8LP", "USW Lite 8 PoE", "7.1.26.15869", 8, poe_ports=(1, 2, 3, 4)),
}


@dataclass
class State:
    adopted: bool = False
    authkey: str | None = None
    gcm: bool = False
    cfgversion: str | None = None
    version: str | None = None
    stun_url: str | None = None
    inform_url: str | None = None
    mgmt: dict = field(default_factory=dict)
    setparam_keys: list = field(default_factory=list)

    @classmethod
    def load(cls, path: str | None) -> "State":
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return cls(**json.load(f))
        return cls()

    def save(self, path: str | None) -> None:
        if not path:
            return
        directory = os.path.dirname(os.path.abspath(path))
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".emu-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.__dict__, f, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


class Device:
    def __init__(self, profile: Profile, mac: str, url: str, ip: str, state: State,
                 state_path: str | None = None, hostname: str | None = None, emit=print):
        mac_bytes(mac)
        self.profile, self.mac, self.ip, self.state = profile, mac.lower(), ip, state
        self.initial_url = url
        self.url = state.inform_url or url
        self.state_path, self.emit = state_path, emit
        self.hostname = hostname or f"emu-{profile.kind}-{self.mac[-5:].replace(':', '')}"
        self.state.version = self.state.version or profile.version
        self.boot = time.time()
        self.interval = 10
        self.locating = False
        self.counter = 0
        self.mapped = (ip, 36424)
        self.udp: socket.socket | None = None

    # --- payload -------------------------------------------------------
    def _port(self, idx: int) -> dict:
        up = idx == 1 or self.profile.kind == "uap"
        traffic = self.counter * 1500 * (8 if up else 0)
        port = {
            "port_idx": idx, "name": f"Port {idx}", "ifname": f"eth{idx - 1}", "media": "GE",
            "speed": 1000 if up else 0, "full_duplex": up, "up": up, "enable": True, "autoneg": True,
            "is_uplink": idx == 1, "mac_table": [], "stp_state": "forwarding" if up else "disabled",
            "rx_bytes": traffic, "tx_bytes": traffic // 2, "rx_packets": traffic // 1500,
            "tx_packets": traffic // 3000, "rx_errors": 0, "tx_errors": 0, "rx_dropped": 0,
            "tx_dropped": 0, "rx_broadcast": 0, "rx_multicast": 0, "jumbo": False,
            "flowctrl_rx": False, "flowctrl_tx": False, "masked": False, "op_mode": "switch",
        }
        if idx in self.profile.poe_ports:
            port.update(port_poe=True, poe_caps=7, poe_enable=False, poe_mode="auto",
                        poe_power="0.00", poe_voltage="0.00", poe_current="0.00", poe_class="Unknown")
        return port

    def _radios(self) -> list:
        table = []
        for i, band in enumerate(self.profile.radios):
            table.append({
                "name": f"wifi{i}", "radio": band, "channel": 6 if band == "ng" else 36,
                "ht": "20" if band == "ng" else "80", "nss": 2, "tx_power": 20, "max_txpower": 23,
                "min_txpower": 6, "builtin_antenna": True, "builtin_ant_gain": 3,
                "has_dfs": band == "na", "has_fccdfs": band == "na", "is_11ac": band == "na",
                "is_11ax": True, "radio_caps": 0,
            })
        return table

    def payload(self) -> dict:
        now = int(time.time())
        uptime = max(1, now - int(self.boot))
        message = {
            "mac": self.mac, "model": self.profile.model, "model_display": self.profile.display,
            "version": self.state.version, "hostname": self.hostname, "ip": self.ip,
            "netmask": "255.255.255.0", "serial": self.mac.replace(":", "").upper(),
            "inform_url": self.url, "default": not self.state.adopted,
            "state": 2 if self.state.adopted else 0, "time": now, "uptime": uptime,
            "uplink": "eth0", "isolated": False, "locating": self.locating,
            "discovery_response": False, "selfrun_beacon": False, "required_version": "4.0.0",
            "bootrom_version": "unknown", "board_rev": 1, "has_eth1": False, "has_speaker": False,
            "has_fan": False, "has_temperature": False, "connect_request_ip": self.mapped[0],
            "connect_request_port": str(self.mapped[1]),
            "system-stats": {"cpu": "3.0", "mem": "35.0", "uptime": str(uptime)},
            "sys_stats": {"loadavg_1": "0.05", "loadavg_5": "0.04", "loadavg_15": "0.01",
                          "mem_total": 268435456, "mem_used": 94371840, "mem_buffer": 0},
            "if_table": [{"name": "eth0", "mac": self.mac, "ip": self.ip, "netmask": "255.255.255.0",
                          "up": True, "speed": 1000, "full_duplex": True,
                          "rx_bytes": self.counter * 12000, "tx_bytes": self.counter * 6000}],
            "port_table": [self._port(i) for i in range(1, self.profile.ports + 1)],
        }
        inform_ip = self._inform_ip()
        if inform_ip:
            message["inform_ip"] = inform_ip
        if self.state.adopted:
            message["cfgversion"] = self.state.cfgversion or ""
        if self.profile.kind == "uap":
            message.update(radio_table=self._radios(), vap_table=[], radio_table_stats=[],
                           country_code=840)
        else:
            message.update(stp_version="rstp", stp_priority="32768", lldp_table=[],
                           dhcp_server_table=[], mac_table=[], overheating=False,
                           total_max_power=52, gateway_mac="", general_temperature=0,
                           switch_caps={"max_mirror_sessions": 1, "max_aggregate_sessions": 4,
                                        "feature_caps": 0, "vlan_caps": 0})
        return message

    def _inform_ip(self) -> str | None:
        try:
            return socket.getaddrinfo(urlsplit(self.url).hostname, None, socket.AF_INET)[0][4][0]
        except (OSError, IndexError, TypeError):
            return None

    # --- transport -------------------------------------------------------
    def key(self) -> str:
        return self.state.authkey if self.state.adopted and self.state.authkey else DEFAULT_KEY

    def post(self, packet: bytes) -> tuple[int, bytes]:
        parts = urlsplit(self.url)
        conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=30)
        try:
            conn.request("POST", parts.path or "/inform", body=packet, headers={
                "Content-Type": "application/x-binary", "User-Agent": "AirControl Agent v1.0"})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def inform(self) -> dict:
        """Send one inform and act on the answer. Returns the event that was emitted."""
        self.counter += 1
        key = self.key()
        packet = encode(self.payload(), self.mac, key, self.state.adopted and self.state.gcm)
        started = time.monotonic()
        try:
            status, body = self.post(packet)
        except OSError as error:
            return self._event("unreachable", error=str(error))
        elapsed = round(time.monotonic() - started, 3)
        if status == 404 and not self.state.adopted:
            return self._event("pending", status=status, seconds=elapsed)
        if status != 200:
            return self._event("http_error", status=status, seconds=elapsed)
        if not body:
            return self._event("empty_reply", seconds=elapsed)
        try:
            reply = decode(body, key)
        except Exception as error:  # a wrong key shows up as a padding or tag failure
            return self._event("undecodable_reply", error=type(error).__name__, seconds=elapsed)
        return self.handle(reply, elapsed)

    def handle(self, reply: dict, elapsed: float = 0.0) -> dict:
        kind = reply.get("_type")
        if kind == "noop":
            self.interval = int(reply.get("interval", self.interval))
            return self._event("noop", interval=self.interval, seconds=elapsed,
                               provisioned=self.state.cfgversion is not None)
        if kind == "setparam":
            return self._setparam(reply, elapsed)
        if kind == "cmd":
            cmd = reply.get("cmd")
            if cmd in ("set-locate", "unset-locate"):
                self.locating = cmd == "set-locate"
            return self._event("cmd", cmd=cmd, seconds=elapsed)
        if kind == "upgrade":
            self.state.version = reply.get("version") or self.state.version
            self.boot = time.time()
            self.state.save(self.state_path)
            return self._event("upgrade", version=self.state.version, url=reply.get("url"))
        if kind == "reboot":
            self.boot = time.time()
            return self._event("reboot")
        if kind == "setdefault":
            self.state = State(version=self.profile.version)
            self.url = self.initial_url
            self.state.save(self.state_path)
            return self._event("setdefault")
        return self._event("unhandled", type=kind, keys=sorted(reply))

    def _setparam(self, reply: dict, elapsed: float) -> dict:
        first = not self.state.adopted
        mgmt = parse_mgmt_cfg(reply.get("mgmt_cfg", ""))
        if "authkey" in mgmt:
            bytes.fromhex(mgmt["authkey"])
            self.state.authkey = mgmt["authkey"]
            self.state.adopted = True
        if "use_aes_gcm" in mgmt:
            self.state.gcm = mgmt["use_aes_gcm"] == "true"
        if "cfgversion" in mgmt:
            self.state.cfgversion = mgmt["cfgversion"]
        self.state.stun_url = mgmt.get("stun_url", self.state.stun_url)
        if mgmt.get("inform_url") and mgmt["inform_url"] != self.url:
            self.state.inform_url = self.url = mgmt["inform_url"]  # real devices move here
        self.state.mgmt.update(redact(mgmt))
        self.state.setparam_keys = sorted(set(self.state.setparam_keys) | set(reply) - {"_type"})
        self.state.save(self.state_path)
        return self._event("adopted" if first and self.state.adopted else "setparam",
                           keys=sorted(k for k in reply if k != "_type"), seconds=elapsed,
                           cfgversion=self.state.cfgversion, gcm=self.state.gcm,
                           stun_url=self.state.stun_url, inform_url=self.url)

    def stun(self) -> dict:
        target = urlsplit(self.state.stun_url or "")
        if not target.hostname:
            return self._event("stun_skipped")
        try:
            # One socket for good: the push must come back through the same mapping.
            self.udp = self.udp or socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            address, port = stun_binding(target.hostname, target.port or 3478, sock=self.udp)
        except (OSError, ValueError) as error:
            return self._event("stun_failed", error=str(error) or type(error).__name__)
        self.mapped = (address, port)
        return self._event("stun", mapped=f"{address}:{port}")

    def wait(self, seconds: float) -> None:
        """Wait for the next inform, or less when Network pushes."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if not self.udp:
                time.sleep(left)
                return
            self.udp.settimeout(left)
            try:
                if self.udp.recv(2048)[:2] == PUSH:
                    self._event("push")
                    return
            except TimeoutError:
                return
            except OSError:  # an ICMP error, not a push
                time.sleep(min(1, left))

    def _event(self, name: str, **fields) -> dict:
        event = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "device": self.mac,
                 "event": name, **fields}
        self.emit(json.dumps(event, sort_keys=True))
        return event

    def run(self, count: int | None = None, stun_every: int = 30) -> None:
        last_stun = 0.0
        sent = 0
        while count is None or sent < count:
            self.inform()
            sent += 1
            if self.state.adopted and self.state.stun_url and time.time() - last_stun >= stun_every:
                self.stun()
                last_stun = time.time()
            if count is None or sent < count:
                self.wait(self.interval)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kind", choices=sorted(PROFILES), required=True)
    parser.add_argument("--mac", required=True, help="Use a locally administered MAC, e.g. 02:...")
    parser.add_argument("--url", required=True, help="Initial inform URL, e.g. http://host:8080/inform")
    parser.add_argument("--ip", default="192.0.2.10", help="Management IP the device reports")
    parser.add_argument("--state", help="JSON file that keeps adoption state (holds the authkey)")
    parser.add_argument("--hostname")
    parser.add_argument("--model", help="Override the profile's model code")
    parser.add_argument("--firmware", help="Override the profile's firmware version")
    parser.add_argument("--count", type=int, help="Stop after this many informs")
    parser.add_argument("--stun-every", type=int, default=30, help="Seconds between STUN checks")
    args = parser.parse_args(argv)
    if not mac_bytes(args.mac)[0] & 0x02:
        parser.error("Use a locally administered MAC so the emulator cannot collide with hardware")
    profile = PROFILES[args.kind]
    if args.model:
        profile = Profile(**{**profile.__dict__, "model": args.model})
    state = State.load(args.state)
    if args.firmware and not state.version:
        state.version = args.firmware
    device = Device(profile, args.mac, args.url, args.ip, state, args.state, args.hostname,
                    emit=lambda line: print(line, flush=True))
    try:
        device.run(args.count, args.stun_every)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
