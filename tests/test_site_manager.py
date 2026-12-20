import copy
import datetime as dt
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools import site_manager_check as check, site_manager_core as probe


STUN = "162.159.207.0"
TURN = "141.101.90.1"


def rule(ip, port, *protocols):
    return {
        "to": [{"ipBlock": {"cidr": f"{ip}/32"}}],
        "ports": [{"protocol": p, "port": port} for p in protocols],
    }


def policy(name, *rules):
    return {
        "metadata": {"name": name},
        "spec": {
            "policyTypes": ["Egress"],
            "podSelector": {"matchLabels": check.LABELS.copy()},
            "egress": list(rules),
        },
    }


class SiteManagerTest(unittest.TestCase):
    def setUp(self):
        self.core = {
            "metadata": {
                "name": check.CORE,
                "uid": "fixture",
                "labels": check.LABELS.copy(),
            },
            "spec": {
                "containers": [
                    {
                        "name": "core",
                        "image": check.talos_check.REPO
                        + "@"
                        + check.talos_check.check.PIN["manifest"],
                    }
                ]
            },
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "containerStatuses": [
                    {"state": {"running": {}}, "containerID": "fixture"}
                ],
            },
        }
        self.pods = [self.core] + [
            {
                "metadata": {"name": f"split-{role}-0"},
                "status": copy.deepcopy(self.core["status"]),
            }
            for role in check.talos_check.ROLES - {"core"}
        ]
        self.cloud = policy(
            check.CLOUD, rule("8.8.8.8", 443, "TCP"), rule("8.8.8.8", 8883, "TCP")
        )
        self.relay = policy(
            check.RELAY, rule(STUN, 3478, "UDP"), rule(TURN, 3478, "UDP", "TCP")
        )
        self.policies = [self.cloud, self.relay]
        self.dns = {host: ["8.8.8.8"] for host in probe.HOSTS}
        self.dns.update(stun=[STUN], turn=[TURN])
        self.sample = Mock(
            return_value={
                "dns": self.dns,
                "cloud": {"offer_lines": 1},
                "ice": {"binding_timeouts": 2},
                "checks": {"broker_connected": True, "core_online": True},
            }
        )

    def get(self, kind, *args):
        return {
            "namespace": {"metadata": {"uid": check.talos.SYSTEM_UID}},
            "pods": {"items": self.pods},
            "pod": self.core,
            "networkpolicy": {"items": self.policies},
        }[kind]

    def read(self, active=True):
        return check.collect(active, get=self.get, sample=self.sample)

    def test_only_active_mode_receives_pins(self):
        self.read(active=False)
        self.sample.assert_called_once_with(None, 900)
        data = self.read()
        self.sample.assert_called_with({"stun": STUN, "turn": TURN}, 900)
        self.assertTrue(data["checks"]["relay_dns"])
        self.assertFalse(data["dns_gaps"])
        self.assertNotIn(STUN, json.dumps(data))

    def test_wrong_cluster_or_image_stops_before_exec(self):
        get = Mock(return_value={"metadata": {"uid": "wrong"}})
        with self.assertRaisesRegex(RuntimeError, "Wrong cluster"):
            check.collect(True, get=get, sample=self.sample)
        get.assert_called_once_with("namespace", "kube-system")
        self.core["spec"]["containers"][0]["image"] = "different"
        with self.assertRaisesRegex(RuntimeError, "Core identity"):
            self.read()
        self.sample.assert_not_called()

    def test_initializing_or_moving_core(self):
        self.core["status"]["initContainerStatuses"] = [{"state": {"running": {}}}]
        self.assertEqual(self.read()["pods"]["core"], "initializing")
        self.sample.assert_not_called()
        del self.core["status"]["initContainerStatuses"]
        original = copy.deepcopy(self.core)

        def get(kind, *args):
            if kind == "pod":
                original["metadata"]["uid"] = "replacement"
                return original
            return self.get(kind, *args)

        with self.assertRaisesRegex(RuntimeError, "changed"):
            check.collect(get=get, sample=self.sample)

    def test_missing_or_wider_relay_does_not_authorize_traffic(self):
        for variant in (None, "port", "cidr", "role", "extra", "ingress"):
            with self.subTest(variant=variant):
                policy_copy = copy.deepcopy(self.relay)
                spec = policy_copy["spec"]
                first = spec["egress"][0]
                if variant == "port":
                    first["ports"][0]["port"] = 80
                elif variant == "cidr":
                    first["to"][0]["ipBlock"]["cidr"] = "0.0.0.0/0"
                elif variant == "role":
                    spec["podSelector"] = {}
                elif variant == "extra":
                    first["ports"].append({"port": 3478, "protocol": "TCP"})
                elif variant == "ingress":
                    spec["policyTypes"].append("Ingress")
                self.policies = [self.cloud, policy_copy] if variant else [self.cloud]
                report = self.read()
                self.assertFalse(report["checks"]["relay_policy"])
                self.sample.assert_called_with(None, 900)
                self.assertTrue(report["checks"]["broker_connected"])

    def test_during_startup_only_local_observations_run(self):
        self.core["status"]["conditions"][0]["status"] = "False"
        self.sample.return_value["checks"]["https_system"] = False
        report = self.read()
        self.sample.assert_called_once_with(None, 900)
        self.assertFalse(report["checks"]["pods_ready"])
        self.assertEqual(report["pods"]["core"], "unready")
        self.assertFalse(report["checks"]["https_system"])

    def test_real_event_shapes_reduced_inside_core(self):
        stamp = dt.datetime.now(dt.timezone.utc).isoformat()
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(probe, "LOGS", Path(temp)),
            patch.object(probe, "resolve", return_value=[]),
            patch.object(probe, "broker_established", return_value=True),
            patch.object(probe, "core_status", return_value={}),
        ):
            (Path(temp) / "cloud.log").write_text(
                f"{stamp} Received offer ios private-data\n"
                f"{stamp} sending answer ios private-data\n",
                encoding="utf-8",
            )
            (Path(temp) / "webrtc_addon.log").write_text(
                f"{stamp} stun_port.cc:123 Binding request timed out private-data\n"
                f"{stamp} Peer Connection CONNECTION FAILED private-data\n",
                encoding="utf-8",
            )
            result = probe.collect(None, 60)
        self.assertEqual(result["cloud"]["offer_lines"], 1)
        self.assertEqual(result["cloud"]["answer_lines"], 1)
        self.assertEqual(result["ice"]["binding_timeouts"], 1)
        self.assertEqual(result["ice"]["ice_failures"], 1)
        self.assertNotIn("private-data", json.dumps(result))

    def test_drift_and_metrics_are_distinct_from_active_connection(self):
        self.dns["credentials"].append("8.8.4.4")
        self.dns["turn"] = []
        report = self.read()
        self.assertFalse(report["checks"]["relay_dns"])
        self.assertEqual(
            report["dns_gaps"], {"credentials": {"permitted": 1, "resolved": 2}}
        )
        metrics = "\n".join(check.metrics(report))
        self.assertIn('check="broker_connected"} 1', metrics)
        self.assertIn('event="binding_timeouts"} 2', metrics)
        self.assertNotIn("8.8.", metrics)
        self.assertNotIn("fixture", metrics)

    def test_log_window_and_sensitive_fields(self):
        now = dt.datetime(2026, 12, 19, 7, 12, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "test.log"
            patterns = {"binding_timeouts": r"stun_port\.cc.*binding request timed out"}
            self.assertIsNone(probe.recent(log, patterns, now, 900))
            log.write_text("sensitive", encoding="utf-8")
            self.assertIsNone(probe.recent(log, patterns, now, 900))
            log.write_text(
                "2026-12-19T07:11:36.123Z stun_port.cc:123 Binding request timed out sensitive\n"
                "2026-12-19T01:11:36.123-06:00 stun_port.cc:123 Binding request timed out\n"
                "2026-12-19T06:01:36+00:00 stun_port.cc:123 Binding request timed out\n"
                "2026-12-19T08:11:36+00:00 stun_port.cc:123 Binding request timed out\n",
                encoding="utf-8",
            )
            self.assertEqual(
                probe.recent(log, patterns, now, 900),
                {"binding_timeouts": 2, "partial": False},
            )

    def test_probes_fail_closed_before_socket_on_dns_change(self):
        with (
            patch.object(probe.socket, "socket") as udp,
            patch.object(probe.socket, "create_connection") as tcp,
        ):
            for pins in (None, {"stun": STUN, "turn": "1.1.1.1"}):
                self.assertEqual(
                    probe.transport_checks(pins, self.dns),
                    {"stun_binding": None, "turn_tcp": None},
                )
            udp.assert_not_called()
            tcp.assert_not_called()

    def test_transport_probe_sends_no_credentials(self):
        with (
            patch.object(probe.socket, "socket") as udp,
            patch.object(probe.socket, "create_connection") as tcp,
        ):
            sock = udp.return_value.__enter__.return_value

            def reply(size):
                packet = sock.send.call_args.args[0]
                self.assertEqual(len(packet), 20)
                self.assertEqual(packet[:8], struct.pack("!HHI", 1, 0, 0x2112A442))
                return b"\x01\x01" + packet[2:]

            sock.recv.side_effect = reply
            pins = {"stun": STUN, "turn": TURN}
            self.assertEqual(
                probe.transport_checks(pins, self.dns),
                {"stun_binding": True, "turn_tcp": True},
            )
            sock.connect.assert_called_once_with((STUN, 3478))
            tcp.assert_called_once_with((TURN, 3478), timeout=4)
            sock.recv.side_effect = None
            sock.recv.return_value = b"\x01\x01" + bytes(18)
            tcp.side_effect = TimeoutError
            self.assertEqual(
                probe.transport_checks(pins, self.dns),
                {"stun_binding": False, "turn_tcp": False},
            )
