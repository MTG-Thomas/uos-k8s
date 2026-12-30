"""The five bridges share a connection contract, never a network or data volume."""

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from lab.split import bridge

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / "lab"
ROLES = {"db", "mongo", "core", "identity", "network", "tunnel", "rabbit"}
REPO = "example.test/vendor/uos"
COMPONENT = "app.kubernetes.io/component"


def render(layout, chart=LAB, *options):
    return subprocess.run(
        [
            "helm",
            "template",
            "test",
            str(chart),
            "--kube-version",
            "1.35.0",
            "--set-string",
            f"repository={REPO},credentials=test-auth,layout={layout}",
            *options,
        ],
        capture_output=True,
        text=True,
    )


class SplitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rendered = render("split")
        if rendered.returncode:
            raise RuntimeError(rendered.stderr)
        cls.objects = {
            (doc["kind"], doc["metadata"]["name"].removeprefix("test-")): doc
            for doc in yaml.safe_load_all(rendered.stdout)
        }

    def test_network_gets_more_memory_and_others_keep_defaults(self):
        for role in ROLES:
            pod = self.objects["StatefulSet", role]["spec"]["template"]["spec"]
            resources = pod["containers"][0]["resources"]
            expected = {
                "network": {"requests": {"cpu": "500m", "memory": "2Gi"}, "limits": {"memory": "3Gi"}},
                "core": {"requests": {"cpu": "250m", "memory": "512Mi"}, "limits": {"memory": "2Gi"}},
                "identity": {"requests": {"cpu": "250m", "memory": "256Mi"}, "limits": {"memory": "2Gi"}},
            }.get(role, {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"memory": "2Gi"}})
            self.assertEqual(resources, expected, role)
        custom = render("split", LAB, "--set", "resources.db.limits.memory=3Gi")
        db = next(
            d for d in yaml.safe_load_all(custom.stdout)
            if d["kind"] == "StatefulSet" and d["metadata"]["name"] == "test-db"
        )
        self.assertEqual(
            db["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"],
            {"memory": "3Gi"},
        )

    def test_probes_only_report_readiness_and_wait_for_sustained_failure(self):
        variants = (
            [],
            ["--set", "directory.enabled=true,network11.enabled=true",
             "--set-string", f"database.image={PG},network11.postgresImage={PG}"],
        )
        for options in variants:
            rendered = render("split", LAB, *options)
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            pods = [d["spec"]["template"]["spec"] for d in yaml.safe_load_all(rendered.stdout)
                    if d and d["kind"] == "StatefulSet"]
            for pod in pods:
                self.assertEqual(pod["terminationGracePeriodSeconds"], 180)
                self.assertNotIn("restartPolicy", pod)
                for c in pod["containers"]:
                    self.assertNotIn("livenessProbe", c, c["name"])
                    self.assertNotIn("startupProbe", c, c["name"])
                    probe = c["readinessProbe"]
                    self.assertGreaterEqual(probe["periodSeconds"] * probe["failureThreshold"], 120, c["name"])
                    self.assertGreaterEqual(probe["timeoutSeconds"], 15, c["name"])
                    self.assertNotIn("cpu", c["resources"].get("limits", {}), c["name"])
        for script in ("core/ready.sh", "identity/ready.sh", "network/ready.sh"):
            for limit in __import__("re").findall(r"--max-time (\d+)", (LAB / script).read_text()):
                self.assertGreaterEqual(int(limit), 10, script)

    def test_a_lost_lookup_leaves_time_to_connect(self):
        rendered = render(
            "split", LAB, "--set", "network11.enabled=true",
            "--set-string", f"network11.postgresImage={PG}",
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        pods = {d["metadata"]["name"]: d["spec"]["template"]["spec"] for d in yaml.safe_load_all(rendered.stdout)
                if d and d["kind"] == "StatefulSet"}
        self.assertEqual(set(pods), {f"test-{role}" for role in ROLES | {"netdb"}})
        for name, pod in pods.items():
            options = {o["name"]: int(o["value"]) for o in pod["dnsConfig"]["options"]}
            self.assertGreaterEqual(options["attempts"], 2, name)
            self.assertLess(options["timeout"] * options["attempts"], bridge.DIAL - bridge.CONNECT, name)

    def test_one_worker_and_priority_reach_every_role(self):
        roles = ROLES | {"netdb"}
        rendered = render(
            "split", LAB, "--set", "network11.enabled=true",
            "--set", "priorityClassName=console",
            "--set", ",".join(f"preferredNodes.{role}=worker-1" for role in sorted(roles)),
            "--set-string", f"network11.postgresImage={PG}",
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        pods = {d["metadata"]["name"].removeprefix("test-"): d["spec"]["template"]["spec"]
                for d in yaml.safe_load_all(rendered.stdout) if d and d["kind"] == "StatefulSet"}
        self.assertEqual(set(pods), roles)
        for role, pod in pods.items():
            self.assertEqual(pod["priorityClassName"], "console", role)
            self.assertNotIn("topologySpreadConstraints", pod, role)
            affinity = pod["affinity"]["nodeAffinity"]
            self.assertEqual(set(affinity), {"preferredDuringSchedulingIgnoredDuringExecution"}, role)
        for role in ROLES:
            self.assertNotIn("priorityClassName", self.objects["StatefulSet", role]["spec"]["template"]["spec"])

    def test_layout_and_projections(self):
        locked = json.loads((ROOT / "charts/uos/release.json").read_text())
        self.assertNotEqual(render("typo").returncode, 0)
        self.assertEqual(len(self.objects), 22)
        config = self.objects["ConfigMap", "scripts"]["data"]
        for file in ("links.json", "bridge.py"):
            self.assertEqual(
                config[file].strip(), (LAB / "split" / file).read_text().strip()
            )
        for role in ROLES:
            spec = self.objects["StatefulSet", role]["spec"]
            self.assertEqual(spec["replicas"], 1)
            self.assertEqual(
                len(spec.get("volumeClaimTemplates", [])), int(role != "tunnel")
            )
            pod = spec["template"]["spec"]
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertFalse(pod.get("hostNetwork"))
            self.assertEqual([c["name"] for c in pod["containers"]], [role])
            container = pod["containers"][0]
            self.assertIn("readinessProbe", container)
            self.assertFalse(container.get("securityContext", {}).get("privileged"))
            self.assertEqual(container["image"], REPO + "@" + locked["manifest"])
            projected = set()
            for volume in pod["volumes"]:
                self.assertTrue(
                    {"secret", "configMap", "emptyDir"}.intersection(volume)
                )
                if "secret" in volume:
                    secret = volume["secret"]
                    self.assertEqual(secret["defaultMode"], 0o400)
                    projected.update(item["key"] for item in secret["items"])
            expected = {
                "core": {"core"},
                "identity": {"ulp"},
                "db": {"core", "ulp"},
                "mongo": {"ca.crt", "server.pem"},
                "tunnel": {"ca.crt", "client.pem"},
            }.get(role, set())
            if role not in ("db", "mongo"):
                expected.update({"bridge.crt", role + ".pem"})
                self.assertEqual(
                    container["command"][:3], ["python3", "-u", "/bridge/bridge.py"]
                )
            self.assertEqual(projected, expected)

    def test_script_mounts_survive_configmap_rotation(self):
        expected = {
            "mongo": {"database.sh", "mongo-ready.sh"},
            "core": {"start.sh", "launch.py", "manager.py", "ready.sh"},
            "identity": {"start.sh", "ready.sh"},
            "network": {"network.sh", "check-mongo.sh", "ready.sh"},
            "tunnel": {"tunnel.sh"},
            "rabbit": {"rabbit.sh"},
        }
        for layout in ("split", "grouped"):
            docs = list(yaml.safe_load_all(render(layout).stdout))
            data = next(doc["data"] for doc in docs if doc["kind"] == "ConfigMap")
            seen = set()
            for doc in docs:
                if doc["kind"] != "StatefulSet":
                    continue
                pod = doc["spec"]["template"]["spec"]
                volumes = {v["name"]: v for v in pod["volumes"]}
                for container in pod["containers"]:
                    role = container["name"]
                    seen.add(role)
                    mounts = container["volumeMounts"]
                    mount = next(m for m in mounts if m["mountPath"] == "/lab")
                    self.assertNotIn("subPath", mount)
                    self.assertTrue(mount["readOnly"])
                    items = volumes[mount["name"]]["configMap"]["items"]
                    if role == "db":
                        self.assertIn({"key": "db.sh", "path": "db.sh"}, items)
                        continue
                    self.assertEqual({i["path"] for i in items}, expected[role])
                    folder = role if role in {"core", "identity"} else "network"
                    for item in items:
                        source = LAB / folder / item["path"]
                        self.assertEqual(
                            data[item["key"]].strip(), source.read_text().strip()
                        )
            self.assertEqual(seen, ROLES)

    def test_broker_aliases_change_only_split_core(self):
        addresses = ["1.1.1.1", "8.8.8.8"]
        result = render(
            "split", LAB, "--set-json", "siteManagerMqttIPv4=" + json.dumps(addresses)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        objects = {
            (o["kind"], o["metadata"]["name"].removeprefix("test-")): o
            for o in yaml.safe_load_all(result.stdout)
        }
        pod = objects["StatefulSet", "core"]["spec"]["template"]["spec"]
        self.assertEqual(
            pod.pop("hostAliases"),
            [
                {
                    "ip": ip,
                    "hostnames": [
                        "nca-iot-us-west-2.svc.ui.com",
                        "a1ewuiz2p7wdvw-ats.iot.us-west-2.amazonaws.com",
                    ],
                }
                for ip in addresses
            ],
        )
        self.assertEqual(objects, self.objects)

    def test_reject_invalid_broker_overrides(self):
        for layout, addresses in (
            ("grouped", ["1.1.1.1"]),
            ("split", ["1.1.1.1", "1.1.1.1"]),
            ("split", ["1.1.1.1", "8.8.8.8", "8.8.4.4"]),
            ("split", ["10.96.0.10"]),
            ("split", ["169.254.169.254"]),
            ("split", ["example.com"]),
            ("split", ["::1"]),
        ):
            with self.subTest(layout=layout, addresses=addresses):
                result = render(
                    layout,
                    LAB,
                    "--set-json",
                    "siteManagerMqttIPv4=" + json.dumps(addresses),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("siteManagerMqttIPv4", result.stderr)

    def test_core_readiness_stays_off_the_internal_api(self):
        # :11081/api/system waits on Network and stalled 40 s every ~15 minutes.
        script = "\n".join(
            line for line in (LAB / "core/ready.sh").read_text().splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn("11081", script)
        self.assertIn("--max-time 10 https://127.0.0.1/api/system", script)
        self.assertIn("--max-time 10 -o /dev/null -w '%{http_code}' https://127.0.0.1/api/ping", script)

    def test_launcher_edit_only_rolls_its_owner(self):
        with TemporaryDirectory() as directory:
            chart = shutil.copytree(LAB, Path(directory) / "lab")
            with (chart / "network/network.sh").open("a") as launcher:
                launcher.write("\n# test change\n")
            result = render("split", chart)
            self.assertEqual(result.returncode, 0, result.stderr)
            changed = set()
            for obj in yaml.safe_load_all(result.stdout):
                if obj["kind"] != "StatefulSet":
                    continue
                role = obj["metadata"]["name"].removeprefix("test-")
                original = self.objects["StatefulSet", role]

                def checksum(sts):
                    return sts["spec"]["template"]["metadata"]["annotations"][
                        "checksum/scripts"
                    ]

                if checksum(original) != checksum(obj):
                    changed.add(role)
            self.assertEqual(changed, {"network"})

    def test_closed_service_graph(self):
        ingress, egress = set(), set()
        for role in ROLES:
            service = self.objects["Service", role]["spec"]
            policy = self.objects["NetworkPolicy", role]["spec"]
            selector = self.objects["StatefulSet", role]["spec"]["selector"][
                "matchLabels"
            ]
            self.assertEqual(policy["podSelector"]["matchLabels"], selector)
            self.assertEqual(service["selector"], selector)
            self.assertEqual(service["clusterIP"], "None")
            self.assertEqual(policy["policyTypes"], ["Ingress", "Egress"])
            self.assertEqual(
                service.get("publishNotReadyAddresses", False),
                role not in ("db", "mongo"),
            )
            for direction in ("ingress", "egress"):
                for rule in policy[direction]:
                    for peer in rule.get("from", rule.get("to")):
                        if "namespaceSelector" in peer:
                            self.assertEqual(direction, "egress")
                            self.assertEqual(
                                peer["namespaceSelector"]["matchLabels"],
                                {"kubernetes.io/metadata.name": "kube-system"},
                            )
                            self.assertEqual(
                                peer["podSelector"]["matchLabels"],
                                {"k8s-app": "kube-dns"},
                            )
                            self.assertEqual({p["port"] for p in rule["ports"]}, {53})
                            continue
                        labels = peer["podSelector"]["matchLabels"]
                        self.assertEqual(labels["app.kubernetes.io/instance"], "test")
                        for item in rule["ports"]:
                            self.assertEqual(item["protocol"], "TCP")
                            if direction == "ingress":
                                ingress.add((labels[COMPONENT], role, item["port"]))
                            else:
                                egress.add((role, labels[COMPONENT], item["port"]))
        self.assertEqual(ingress, egress)
        self.assertEqual(
            ingress,
            {
                ("core", "db", 5432),
                ("identity", "db", 5432),
                ("tunnel", "mongo", 27117),
                ("core", "network", 18080),
                ("core", "network", 18081),
                ("identity", "network", 18081),
                ("core", "identity", 19080),
                ("core", "identity", 19081),
                ("identity", "core", 21081),
                ("identity", "core", 21082),
                ("identity", "core", 21090),
                ("network", "core", 21081),
                ("network", "core", 21051),
                ("network", "core", 21082),
                ("network", "core", 21090),
                ("network", "core", 20443),
                ("network", "identity", 19080),
                ("network", "rabbit", 15672),
                ("network", "rabbit", 15673),
                ("network", "tunnel", 37117),
            },
        )


class BridgeTest(unittest.TestCase):
    def test_unavailable_peer_does_not_crash_core(self):
        with patch.object(bridge.http.client, "HTTPConnection") as http:
            response = http.return_value.getresponse.return_value
            response.status = 200
            for data in (
                b"null",
                b"[]",
                b'{"meta":null}',
                b'{"meta":{"server_running":"false"}}',
            ):
                response.read.return_value = data
                self.assertFalse(bridge.available(8081, "/status"))
            response.read.return_value = b'{"meta":{"server_running":true}}'
            self.assertTrue(bridge.available(8081, "/status"))
            response.read.return_value = b'["not a manifest"]'
            self.assertFalse(bridge.available(9080, "/api/v2/info"))

    def test_status_relay_reads_only_status(self):
        self.assertEqual(
            bridge.status_of(b'READY=1\nSTATUS={"a":1}\nSTATUS={"a":2}'), b'{"a":2}'
        )
        self.assertIsNone(bridge.status_of(b"WATCHDOG=1"))
        with self.assertRaises(UnicodeDecodeError):
            bridge.status_of(b"STATUS=\xff")

    def test_status_sender_role(self):
        self.assertEqual(bridge.role_of({"subjectAltName": (("DNS", "network.uos"),)}), "network")
        self.assertIsNone(bridge.role_of({"subjectAltName": (("DNS", "x.example"),)}))
        self.assertIsNone(
            bridge.role_of({"subjectAltName": (("DNS", "a.uos"), ("DNS", "b.uos"))})
        )
        self.assertIsNone(bridge.role_of(None))

    def test_role_matching(self):
        cert = {"subjectAltName": (("DNS", "core.uos"),)}
        self.assertTrue(bridge.allowed(cert, ["core"]))
        self.assertFalse(bridge.allowed(cert, ["network"]))
        self.assertFalse(bridge.allowed({}, ["core"]))

    def test_public_files_only(self):
        key = dict(kty="RSA", n="public", e="AQAB", alg="RS256", kid="test", use="sig")
        data = json.dumps({"keys": [key]}).encode()
        self.assertEqual(bridge.validate("jwks", data), data)
        for sample in (
            b'{"keys":[]}',
            b"null",
            b'{"keys":[null]}',
            b'{"keys":true}',
            json.dumps({"keys": [dict(key, d="private")]}).encode(),
            b"x" * (bridge.LIMIT + 1),
        ):
            with self.assertRaises(ValueError):
                bridge.validate("jwks", sample)
        with self.assertRaises(ValueError):
            bridge.validate("ca", b"-----BEGIN PRIVATE KEY-----")


class DialTest(unittest.IsolatedAsyncioTestCase):
    """Opening a connection survives a lost lookup or a short gap."""

    def setUp(self):
        for state in (bridge.ADDRESSES, bridge.LOOKUPS, bridge.REPORTED):
            state.clear()
        self.lookups, self.dialed = [], []
        patches = [
            patch.object(bridge, "PAUSES", (0, 0, None)),
            patch.object(bridge.asyncio, "open_connection", self.connect),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    async def asyncSetUp(self):
        patch.object(asyncio.get_running_loop(), "getaddrinfo", self.resolve).start()
        self.addCleanup(patch.stopall)

    async def resolve(self, host, port, **_):
        answer = self.lookups.pop(0)
        if answer is None:
            await asyncio.sleep(3600)
        if isinstance(answer, Exception):
            raise answer
        return [(2, 1, 6, "", (answer, port))]

    async def connect(self, ip, port, ssl, server_hostname):
        self.dialed.append((ip, server_hostname))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def dial(self):
        return bridge.dial("ctx", "test", "core", 443)

    async def test_failed_lookup_reuses_the_last_working_address(self):
        self.lookups = ["10.0.0.1", socket.gaierror(-3, "try again")]
        self.answers = ["first", "second"]
        self.assertEqual([await self.dial(), await self.dial()], ["first", "second"])
        self.assertEqual(self.dialed, [("10.0.0.1", "core.uos")] * 2)

    async def test_hung_lookup_reuses_the_last_working_address(self):
        self.lookups, self.answers = ["10.0.0.1", None], ["first", "second"]
        await self.dial()
        with patch.object(bridge, "LOOKUP", 0.01):
            self.assertEqual(await self.dial(), "second")
        self.assertEqual(len(bridge.LOOKUPS), 1)  # Later calls share the hung one.

    async def test_moved_peer_is_found_again(self):
        self.lookups = ["10.0.0.1", "10.0.0.2"]
        self.answers = [ConnectionRefusedError(), "moved"]
        self.assertEqual(await self.dial(), "moved")
        self.assertEqual(bridge.ADDRESSES, {"test-core": "10.0.0.2"})

    async def test_an_address_that_never_worked_is_not_kept(self):
        self.lookups, self.answers = ["10.0.0.9"] * 3, [ConnectionRefusedError()] * 3
        with patch("builtins.print") as log, self.assertRaises(ConnectionRefusedError):
            await self.dial()
        self.assertEqual((len(self.dialed), bridge.ADDRESSES), (3, {}))
        log.assert_called_once_with("Bridge cannot reach", "core", "ConnectionRefusedError", flush=True)

    async def test_the_whole_attempt_has_one_limit(self):
        self.lookups = [None]
        with patch.object(bridge, "DIAL", 0.02), patch("builtins.print"), self.assertRaises(TimeoutError):
            await self.dial()

    def test_limits_fit_the_callers(self):
        self.assertLess(bridge.LOOKUP + bridge.CONNECT, bridge.DIAL)
        for script in ("core/ready.sh", "identity/ready.sh", "network/ready.sh"):
            for limit in re.findall(r"--max-time (\d+)", (LAB / script).read_text()):
                self.assertGreater(int(limit), bridge.DIAL, script)


PG = "docker.io/library/postgres@sha256:" + "f" * 64


class Network11Test(unittest.TestCase):
    """The opt-in Network 11 rehearsal adds one database and one edge."""

    @classmethod
    def setUpClass(cls):
        on = render("split", LAB, "--set", "network11.enabled=true",
                    "--set-string", "network11.postgresImage=" + PG)
        if on.returncode:
            raise RuntimeError(on.stderr)
        cls.on = {
            (doc["kind"], doc["metadata"]["name"].removeprefix("test-")): doc
            for doc in yaml.safe_load_all(on.stdout)
        }
        off = render("split")
        cls.off = {
            (doc["kind"], doc["metadata"]["name"].removeprefix("test-")): doc
            for doc in yaml.safe_load_all(off.stdout)
        }

    def checksum(self, objects, role):
        return objects["StatefulSet", role]["spec"]["template"]["metadata"][
            "annotations"]["checksum/scripts"]

    def test_off_by_default(self):
        self.assertFalse([k for k in self.off if "netdb" in k[1]])
        self.assertFalse(
            [k for k in self.off["ConfigMap", "scripts"]["data"] if "network11" in k]
        )

    def test_only_network_and_its_database_change(self):
        added = set(self.on) - set(self.off)
        self.assertEqual(
            added,
            {("StatefulSet", "netdb"), ("Service", "netdb"),
             ("NetworkPolicy", "netdb"), ("NetworkPolicy", "network-netdb")},
        )
        for role in ROLES - {"network", "core"}:
            self.assertEqual(self.on["StatefulSet", role], self.off["StatefulSet", role])
        for role in ("network", "core"):
            self.assertNotEqual(self.checksum(self.on, role), self.checksum(self.off, role))

    def test_core_fetches_the_running_networks_ui(self):
        def scripts(objects):
            volumes = objects["StatefulSet", "core"]["spec"]["template"]["spec"]["volumes"]
            (volume,) = [v for v in volumes if v["name"] == "scripts-core"]
            return volume["configMap"]["items"]

        item = {"key": "network11-ui.conf", "path": "ui.conf"}
        self.assertEqual([i for i in scripts(self.on) if i not in scripts(self.off)], [item])
        conf = self.on["ConfigMap", "scripts"]["data"]["network11-ui.conf"]
        # Core's session check runs before the rewrite, for static names only.
        self.assertLess(conf.index("/auth.conf;"), conf.index("rewrite "))
        self.assertIn("proxy_pass http://127.0.0.1:8081;", conf)
        self.assertIn("proxy_intercept_errors on;", conf)
        (pattern,) = re.findall(r"^location ~ (\S+) \{$", conf, re.M)
        for path, match in (
            ("/app-assets/network/react/js/swai.7392580235e50e116f0f.js", True),
            ("/app-assets/network/angular/images/grid@2x.png", True),
            ("/app-assets/network/..;/api/self", False),
            ("/app-assets/users/main.js", False),
        ):
            self.assertEqual(bool(re.match(pattern, path)), match, path)

    def test_core_errors_are_never_cached(self):
        start = self.off["ConfigMap", "scripts"]["data"]["core-start.sh"]
        self.assertIn('add_header Cache-Control "no-store" always;', start)
        self.assertLess(start.index("no-store"), start.index("nginx -c "))
        self.assertLess(start.index("network-ui.conf"), start.index("nginx -c "))

    def test_database_is_reachable_only_from_network(self):
        policy = self.on["NetworkPolicy", "netdb"]["spec"]
        self.assertEqual(policy["egress"], [])
        (rule,) = policy["ingress"]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 5432}])
        (peer,) = rule["from"]
        self.assertEqual(peer["podSelector"]["matchLabels"][COMPONENT], "network")
        extra = self.on["NetworkPolicy", "network-netdb"]["spec"]
        self.assertEqual(extra["policyTypes"], ["Egress"])
        (rule,) = extra["egress"]
        self.assertEqual(rule["to"][0]["podSelector"]["matchLabels"][COMPONENT], "netdb")
        self.assertEqual(self.on["Service", "netdb"]["spec"]["clusterIP"], "None")

    def test_network_gets_the_databases_own_client(self):
        def pod(objects):
            return objects["StatefulSet", "network"]["spec"]["template"]["spec"]

        # pg_dump refuses a newer server: Network 11.1.65 then stops before
        # its migration (seen on a restored copy, 2026-12-23).
        (client,) = pod(self.on)["initContainers"]
        self.assertEqual(client["name"], "postgres-client")
        self.assertEqual(client["image"], PG)
        self.assertTrue(client["securityContext"]["runAsNonRoot"])
        self.assertEqual(client["volumeMounts"], [{"name": "postgres-client", "mountPath": "/client"}])
        (app,) = pod(self.on)["containers"]
        self.assertIn(
            {"name": "postgres-client", "mountPath": "/postgres-client", "readOnly": True},
            app["volumeMounts"],
        )
        self.assertNotIn("initContainers", pod(self.off))
        script = (LAB / "network11/network.sh").read_text(encoding="utf-8")
        self.assertLess(script.index("dpkg -i"), script.index("client=$(echo /postgres-client/*)"))
        self.assertLess(script.index("Expected $tool $major"), script.index("exec setpriv"))

    def test_password_only_as_a_file(self):
        pod = self.on["StatefulSet", "netdb"]["spec"]["template"]["spec"]
        (db,) = pod["containers"]
        self.assertEqual(db["image"], PG)
        self.assertNotIn("env", db)
        network = self.on["StatefulSet", "network"]["spec"]["template"]["spec"]
        (app,) = network["containers"]
        env = {e["name"]: e for e in app["env"]}
        self.assertEqual(env["PGHOST"]["value"], "test-netdb")
        self.assertFalse([e for e in env if "PASSWORD" in e])
        for spec in (pod, network):
            (secret,) = [v["secret"] for v in spec["volumes"] if v["name"] == "network-auth"]
            self.assertEqual(secret["items"], [{"key": "network", "path": "password"}])
            self.assertEqual(secret["defaultMode"], 0o400)

    STUN = "network11.stun.deviceHost=stun.example.com,network11.stun.relayHost=10.0.0.4"

    def test_stun_relay_is_opt_in(self):
        base = ("--set", "network11.enabled=true", "--set-string", "network11.postgresImage=" + PG)
        out = render("split", LAB, *base, "--set", self.STUN + ",network11.stun.relayPort=80")
        self.assertEqual(out.returncode, 0, out.stderr)
        (env,) = [
            {e["name"]: e.get("value") for e in doc["spec"]["template"]["spec"]["containers"][0]["env"]}
            for doc in yaml.safe_load_all(out.stdout)
            if doc["kind"] == "StatefulSet" and doc["metadata"]["name"] == "test-network"
        ]
        self.assertEqual(
            {k: v for k, v in env.items() if k.startswith("STUN")},
            {"STUN_DEVICE_HOST": "stun.example.com", "STUN_RELAY_HOST": "10.0.0.4", "STUN_RELAY_PORT": "80"},
        )
        self.assertNotIn("STUN_DEVICE_HOST", str(self.on["StatefulSet", "network"]))
        for bad in (self.STUN, "network11.stun.relayPort=80", "network11.stun.typo=1"):
            self.assertNotEqual(render("split", LAB, *base, "--set", bad).returncode, 0, bad)

    @unittest.skipIf(os.name == "nt", "Runs GNU sed and bash")
    def test_stun_keys_follow_the_values(self):
        script = (LAB / "network11/network.sh").read_text(encoding="utf-8")
        block = script[script.index("sed -i -e '/^stun"):script.index("migrated=false")]
        with TemporaryDirectory() as folder:
            props = Path(folder, "system.properties")
            props.write_text("uuid=a\nstun.type=old\nunifi.stun.port=3478")
            on = {"STUN_DEVICE_HOST": "stun.example.com", "STUN_RELAY_HOST": "10.0.0.4", "STUN_RELAY_PORT": "80"}
            keep = ["uuid=a", "unifi.stun.port=3478"]
            relay = ["stun.type=ubic", "stun.ubic.device_host=stun.example.com",
                     "stun.ubic.host=10.0.0.4", "stun.ubic.port=80"]
            for extra, want in ((on, keep + relay), (on, keep + relay), ({}, keep)):
                subprocess.run(["bash", "-euc", block], check=True,
                               env={"PATH": os.environ["PATH"], "props": str(props), **extra})
                self.assertEqual(props.read_text().splitlines(), want)

    def test_requires_split_and_a_pinned_database(self):
        for options in (
            ("--set", "network11.enabled=true", "--set-string", "network11.postgresImage=postgres:19"),
            ("--set", "network11.enabled=true"),
        ):
            self.assertNotEqual(render("split", LAB, *options).returncode, 0)
        self.assertNotEqual(
            render("grouped", LAB, "--set", "network11.enabled=true",
                   "--set-string", "network11.postgresImage=" + PG).returncode, 0)


class DatabaseTest(unittest.TestCase):
    """database.image moves Core and Identity's PostgreSQL to the upstream image."""

    @classmethod
    def setUpClass(cls):
        def objects(*options):
            out = render("split", LAB, *options)
            if out.returncode:
                raise RuntimeError(out.stderr)
            return {
                (doc["kind"], doc["metadata"]["name"].removeprefix("test-")): doc
                for doc in yaml.safe_load_all(out.stdout)
            }

        cls.off = objects()
        cls.on = objects("--set-string", "database.image=" + PG)

    def pod(self, objects, role):
        return objects["StatefulSet", role]["spec"]["template"]["spec"]

    def test_off_by_default(self):
        self.assertFalse(
            [k for k in self.off["ConfigMap", "scripts"]["data"] if k.startswith("postgres-")]
        )
        (db,) = self.pod(self.off, "db")["containers"]
        self.assertTrue(db["image"].startswith(REPO + "@"))
        self.assertEqual(db["command"], ["/bin/bash", "/lab/db.sh"])

    def test_only_db_and_identity_change(self):
        self.assertEqual(set(self.on), set(self.off))
        for role in ROLES - {"db", "identity"}:
            self.assertEqual(self.on["StatefulSet", role], self.off["StatefulSet", role])
        (db,) = self.pod(self.on, "db")["containers"]
        self.assertEqual(db["image"], PG)
        self.assertEqual(db["command"], ["/bin/bash", "/lab/postgres/db.sh"])
        self.assertIn("$PG_MAJOR", db["lifecycle"]["preStop"]["exec"]["command"][-1])
        (items,) = [v["configMap"]["items"] for v in self.pod(self.on, "db")["volumes"]
                    if v["name"] == "scripts"]
        paths = {i["path"]: i["key"] for i in items}
        self.assertEqual(paths["postgres/db.sh"], "postgres-db.sh")
        self.assertEqual(paths["postgres/counts.sql"], "postgres-counts.sql")
        # Identity keeps the vendor image and wraps its usual start script.
        identity = self.pod(self.on, "identity")
        (app,) = identity["containers"]
        self.assertTrue(app["image"].startswith(REPO + "@"))
        self.assertEqual(app["command"][-1], "/lab/identity.sh")
        (items,) = [v["configMap"]["items"] for v in identity["volumes"]
                    if v["name"] == "scripts-identity"]
        self.assertEqual(
            [(i["key"], i["path"]) for i in items],
            [("postgres-identity.sh", "identity.sh"), ("identity-start.sh", "start.sh"),
             ("identity-ready.sh", "ready.sh")],
        )

    def test_requires_split_and_a_digest(self):
        self.assertNotEqual(
            render("split", LAB, "--set-string", "database.image=postgres:19").returncode, 0)
        self.assertNotEqual(
            render("grouped", LAB, "--set-string", "database.image=" + PG).returncode, 0)

    def test_identity_patch_keeps_the_binary_length(self):
        script = (LAB / "postgres/identity.sh").read_text(encoding="utf-8")
        old, new = b"AND s.table_schema = $2", b" AND s.table_schema =$2"
        self.assertEqual(len(old), len(new))
        self.assertIn('old, new = b"AND s.table_schema = $2", b" AND s.table_schema =$2"', script)
        self.assertIn("exec /bin/bash /lab/start.sh", script)

    def test_upgrade_and_rollback_guards(self):
        vendor = (LAB / "db.sh").read_text(encoding="utf-8")
        upstream = (LAB / "postgres/db.sh").read_text(encoding="utf-8")
        self.assertIn("/pg/[0-9]*.initialized", vendor)
        self.assertIn("! -e /pg/rollback", vendor)
        self.assertIn("-e /pg/rollback", upstream)
        self.assertIn("cmp -s /pg/migrate/counts /pg/migrate/restored", upstream)
        # The restored cluster's marker is written only after the counts match.
        self.assertLess(upstream.index("cmp -s"), upstream.index('.initialized"'))
        self.assertNotIn("/pg/main", upstream.split("exec setpriv")[1])


class DatabaseToolsTest(unittest.TestCase):
    def test_db_may_run_only_the_reviewed_postgres(self):
        from tools import talos_check

        def pod(role, image, running):
            return {
                "metadata": {"name": f"split-{role}-0", "uid": "u",
                             "labels": {COMPONENT: role}},
                "spec": {
                    "nodeName": "w", "automountServiceAccountToken": False,
                    "containers": [{"name": role, "image": image}],
                    "initContainers": [],
                    "volumes": [{"persistentVolumeClaim": {"claimName": f"state-split-{role}-0"}}],
                },
                "status": {"podIP": "10.0.0.1", "containerStatuses": [
                    {"name": role, "ready": True, "imageID": running, "containerID": "c"}]},
            }

        pg = talos_check.POSTGRES
        digest = pg.split("@")[1]
        self.assertEqual(talos_check.verify_pod(pod("db", pg, pg), {"w"})[0], "db")
        self.assertEqual(
            talos_check.verify_pod(pod("db", pg, "docker.io/library/postgres@" + digest), {"w"})[0],
            "db")
        for role, image, running in (
            ("db", pg, "docker.io/library/postgres@sha256:" + "0" * 64),
            ("db", PG, PG),
            ("mongo", pg, pg),
        ):
            with self.assertRaises(RuntimeError):
                talos_check.verify_pod(pod(role, image, running), {"w"})

    def test_helpers_use_core_for_the_vendor_image(self):
        from tools import checkpoint, talos_check

        vendor = talos_check.REPO + "@sha256:" + "a" * 64
        specs = {
            "core": {"containers": [{"image": vendor}], "affinity": {"a": 1}},
            "db": {"containers": [{"image": talos_check.POSTGRES}], "affinity": {"a": 1}},
        }
        with patch.object(checkpoint, "statefulset",
                          lambda ns, role: {"spec": {"template": {"spec": specs[role]}}}):
            self.assertEqual(checkpoint.vendor("ns"), (vendor, {"a": 1}))
            specs["core"]["containers"][0]["image"] = talos_check.POSTGRES
            with self.assertRaises(RuntimeError):
                checkpoint.vendor("ns")

    def test_upgrade_tool_uses_the_shared_counts(self):
        from tools import postgres_upgrade

        self.assertIn("query_to_xml", postgres_upgrade.COUNTS)
        script = postgres_upgrade.DUMP.replace("@COUNTS@", postgres_upgrade.COUNTS.strip())
        self.assertNotIn("@COUNTS@", script)
        self.assertIn("mv /pg/migrate/counts.partial /pg/migrate/counts", script)
        self.assertLess(script.index("pg_dump"), script.index("counts.partial\nmv"))


class Network11ToolsTest(unittest.TestCase):
    """Network 11 adds a database to checkpoints and a one-way guard."""

    def test_network10_refuses_migrated_data_before_java(self):
        script = (LAB / "network/network.sh").read_text(encoding="utf-8")
        guard = script.index('if [[ -s "$UNIFI_DATA_DIR/db_migrator/version" ]]; then')
        self.assertLess(guard, script.index("system.properties"))
        self.assertLess(guard, script.index("exec setpriv"))

    def test_network11_never_downgrades_a_newer_image(self):
        script = (LAB / "network11/network.sh").read_text(encoding="utf-8")
        self.assertLess(
            script.index('dpkg --compare-versions "$have" gt "$want"'),
            script.index("dpkg -i"),
        )

    def test_checkpoint_stops_netdb_with_the_databases(self):
        from tools import checkpoint

        with patch.object(checkpoint, "network11", lambda ns: False):
            self.assertEqual(checkpoint.order("ns"), checkpoint.STOP)
            self.assertEqual(checkpoint.claims("ns"), checkpoint.CLAIMS)
        with patch.object(checkpoint, "network11", lambda ns: True):
            groups = checkpoint.order("ns")
            self.assertEqual(groups[:-1], checkpoint.STOP[:-1])
            self.assertEqual(groups[-1], ("db", "mongo", "netdb"))
            self.assertEqual(checkpoint.claims("ns")[-1], "netdb")

    def test_manifest_may_hold_netdb_only(self):
        from tools import checkpoint

        entry = {"bytes": 1, "sha256": "0" * 64}
        six = {role: entry for role in checkpoint.CLAIMS}
        self.assertEqual(checkpoint.archived({"claims": six}), checkpoint.CLAIMS)
        self.assertEqual(
            checkpoint.archived({"claims": {**six, "netdb": entry}})[-1], "netdb"
        )
        for claims in ({**six, "other": entry}, {k: v for k, v in six.items() if k != "db"}):
            with self.assertRaises(RuntimeError):
                checkpoint.archived({"claims": claims})

    def test_rewind_resets_the_inherited_setgid_root(self):
        from tools import checkpoint

        # Directories extracted under a setgid root inherit the bit, which the
        # archive does not record (seen on the db claim, 2026-12-21).
        empty, reset = checkpoint.EMPTY.split(" && ")
        self.assertIn("-mindepth 1", empty)
        self.assertEqual(reset, "chmod g-s /state")

    def test_netdb_runs_only_the_reviewed_postgres(self):
        from tools import talos_check

        def pod(image):
            return {
                "metadata": {"name": "split-netdb-0", "uid": "u", "labels": {COMPONENT: "netdb"}},
                "spec": {
                    "nodeName": "w", "automountServiceAccountToken": False,
                    "containers": [{"name": "netdb", "image": image}],
                    "volumes": [{"persistentVolumeClaim": {"claimName": "state-split-netdb-0"}}],
                },
                "status": {"podIP": "10.0.0.2", "containerStatuses": [
                    {"name": "netdb", "ready": True, "imageID": image, "containerID": "c"}]},
            }

        self.assertEqual(talos_check.verify_pod(pod(talos_check.POSTGRES), {"w"})[0], "netdb")
        vendor = talos_check.REPO + "@" + talos_check.check.PIN["manifest"]
        for image in (vendor, PG):
            with self.assertRaises(RuntimeError):
                talos_check.verify_pod(pod(image), {"w"})

    def test_network_may_run_only_the_reviewed_client(self):
        from tools import talos_check

        vendor = talos_check.REPO + "@" + talos_check.check.PIN["manifest"]

        def pod(*init):
            return {
                "metadata": {"name": "split-network-0", "uid": "u", "labels": {COMPONENT: "network"}},
                "spec": {
                    "nodeName": "w", "automountServiceAccountToken": False,
                    "containers": [{"name": "network", "image": vendor}],
                    "initContainers": [{"name": n, "image": i} for n, i in init],
                    "volumes": [{"persistentVolumeClaim": {"claimName": "state-split-network-0"}}],
                },
                "status": {"podIP": "10.0.0.3", "containerStatuses": [
                    {"name": "network", "ready": True, "imageID": vendor, "containerID": "c"}]},
            }

        client = ("postgres-client", talos_check.POSTGRES)
        for init in ((), (client,)):
            self.assertEqual(talos_check.verify_pod(pod(*init), {"w"})[0], "network")
        for init in (("postgres-client", PG),), (("other", vendor),), (client, client):
            with self.assertRaises(RuntimeError):
                talos_check.verify_pod(pod(*init), {"w"})

    def test_network11_check_needs_matching_client_tools(self):
        from tools import talos_check

        def run(client, tables="89"):
            def execute(role, script, container=None):
                if "pg_dump --version" in script:
                    return "".join(f"{t} (PostgreSQL) {client} (Debian)\n" for t in ("pg_dump", "pg_restore"))
                if "PG_MAJOR" in script:
                    return "19\n"
                return talos_check.NETWORK11 if role == "network" else tables
            return talos_check.verify_network11(execute)

        with self.assertRaisesRegex(RuntimeError, "do not match"):
            run("16.16")
        run("19.0")

    def test_tool_pins_the_launcher_version_and_packages(self):
        from tools import network11, talos_check

        launcher = (LAB / "network11/network.sh").read_text(encoding="utf-8")
        self.assertIn("want=" + talos_check.NETWORK11 + "-", launcher)
        for name, digest in network11.PACKAGES.items():
            self.assertIn(f"{digest}  {name}", launcher)

    def test_netdb_claim_size_matches_the_chart(self):
        from tools import talos

        template = (LAB / "templates/network11.yaml").read_text(encoding="utf-8")
        self.assertIn(f'storage.netdb | default "{talos.NETDB_SIZE}"', template)
        values = yaml.safe_load((LAB / "values.yaml").read_text(encoding="utf-8"))
        self.assertEqual(values["storage"]["netdb"], talos.NETDB_SIZE)


class DirectoryTest(unittest.TestCase):
    """directory adds unifi-directory beside Identity and one bridge from Core."""

    @classmethod
    def setUpClass(cls):
        def objects(*options):
            out = render("split", LAB, "--set-string", "database.image=" + PG, *options)
            if out.returncode:
                raise RuntimeError(out.stderr)
            return {
                (doc["kind"], doc["metadata"]["name"].removeprefix("test-")): doc
                for doc in yaml.safe_load_all(out.stdout)
            }

        cls.off = objects()
        cls.on = objects("--set", "directory.enabled=true")

    def pod(self, objects, role):
        return objects["StatefulSet", role]["spec"]["template"]["spec"]

    def test_off_by_default(self):
        data = self.off["ConfigMap", "scripts"]["data"]
        self.assertFalse([k for k in data if "directory" in k])
        self.assertEqual(
            [c["name"] for c in self.pod(self.off, "identity")["containers"]], ["identity"])
        self.assertNotIn("19083", json.loads(data["links.json"])["identity"])

    def test_only_db_core_and_identity_restart(self):
        self.assertEqual(set(self.on), set(self.off))
        for role in ROLES - {"db", "core", "identity"}:
            self.assertEqual(self.on["StatefulSet", role], self.off["StatefulSet", role])
        changed = {k for k in self.on if self.on[k] != self.off[k]}
        self.assertEqual(changed, {
            ("ConfigMap", "scripts"), ("StatefulSet", "db"), ("StatefulSet", "core"),
            ("StatefulSet", "identity"), ("Service", "identity"),
            ("NetworkPolicy", "core"), ("NetworkPolicy", "identity"),
        })
        off, on = (o["ConfigMap", "scripts"]["data"] for o in (self.off, self.on))
        self.assertEqual(off["links.json"], on["links.json"])

    def test_one_new_bridge_from_core(self):
        links = json.loads(self.on["ConfigMap", "scripts"]["data"]["links-directory.json"])
        base = json.loads((LAB / "split/links.json").read_text(encoding="utf-8"))
        self.assertEqual(links["identity"].pop("19083"), {"to": 13080, "from": ["core"]})
        self.assertEqual(links, base)
        for role in ROLES - {"db", "mongo"}:
            (items,) = [v["configMap"]["items"] for v in self.pod(self.on, role)["volumes"]
                        if v["name"] == "bridge"]
            key = "links-directory.json" if role in {"core", "identity"} else "links.json"
            self.assertIn({"key": key, "path": "links.json"}, items)
        ports = [p["port"] for p in self.on["Service", "identity"]["spec"]["ports"]]
        self.assertEqual(ports, [19080, 19081, 19083])

    def test_password_only_as_a_file(self):
        identity = self.pod(self.on, "identity")
        names = [c["name"] for c in identity["containers"]]
        self.assertEqual(names, ["identity", "directory"])
        directory = identity["containers"][1]
        self.assertEqual(directory["image"], identity["containers"][0]["image"])
        self.assertEqual(directory["command"], ["/bin/bash", "/lab/directory.sh"])
        self.assertEqual([e["name"] for e in directory["env"]], ["PGHOST"])
        mounts = {m["name"]: m for m in directory["volumeMounts"]}
        self.assertEqual(mounts["state"]["subPath"], "directory")
        self.assertTrue(mounts["ulp-run"]["readOnly"])
        self.assertTrue(mounts["directory-auth"]["readOnly"])
        (db,) = self.pod(self.on, "db")["containers"]
        self.assertIn({"name": "directory-auth", "mountPath": "/auth/directory", "readOnly": True},
                      db["volumeMounts"])
        for spec in (identity, self.pod(self.on, "db")):
            (secret,) = [v["secret"] for v in spec["volumes"] if v["name"] == "directory-auth"]
            self.assertEqual(secret["items"], [{"key": "directory", "path": "password"}])
            self.assertEqual(secret["defaultMode"], 0o400)
        (config,) = [v for v in identity["volumes"] if v["name"] == "directory-config"]
        self.assertEqual(config["emptyDir"], {"medium": "Memory"})

    def test_requires_split_and_the_upstream_database(self):
        self.assertNotEqual(render("split", LAB, "--set", "directory.enabled=true").returncode, 0)
        self.assertNotEqual(
            render("grouped", LAB, "--set", "directory.enabled=true",
                   "--set-string", "database.image=" + PG).returncode, 0)

    def test_scripts(self):
        launcher = (LAB / "directory/directory.sh").read_text(encoding="utf-8")
        self.assertIn(".restore_status", launcher)
        self.assertIn("[[ -S /run/ulp-go/jsonrpc.sock ]]", launcher)
        self.assertTrue(launcher.rstrip().endswith(
            '/usr/sbin/unifi-directory-app --prop "$DIRECTORY_STATIC_DIR/config.props"'))
        self.assertIn("exec setpriv --reuid=unifi-directory", launcher)
        db = (LAB / "postgres/db.sh").read_text(encoding="utf-8")
        block = db[db.index("/auth/directory/password"):db.index("exec setpriv")]
        # Provisioned only once the cluster is initialized, then stopped again.
        self.assertLess(db.index('.initialized"'), db.index("/auth/directory/password"))
        self.assertIn("ALTER ROLE \"unifi-directory\" LOGIN PASSWORD :'pw';", block)
        self.assertIn("host unifi-directory unifi-directory all scram-sha-256", block)
        self.assertIn("-h '' -k /run/postgresql -p 55432", block)
        self.assertIn('pg_ctl" -w -D "$data" stop', block)

    def test_check_accepts_the_directory_only_beside_identity(self):
        from tools import talos_check

        image = talos_check.REPO + "@" + talos_check.check.PIN["manifest"]

        def pod(role, names, ready=True, running=image):
            return {
                "metadata": {"name": f"split-{role}-0", "uid": "u", "labels": {COMPONENT: role}},
                "spec": {
                    "nodeName": "w", "automountServiceAccountToken": False,
                    "containers": [{"name": n, "image": image} for n in names],
                    "initContainers": [{"name": "wait-for-db", "image": image}]
                    if role in {"core", "identity"} else [],
                    "volumes": [{"persistentVolumeClaim": {"claimName": f"state-split-{role}-0"}}],
                },
                "status": {"podIP": "10.0.0.3", "containerStatuses": [
                    {"name": n, "ready": ready or n == role,
                     "imageID": image if n == role else running, "containerID": n}
                    for n in names]},
            }

        role, found = talos_check.verify_pod(pod("identity", ["identity", "directory"]), {"w"})
        self.assertEqual((role, found[-2:]), ("identity", ("identity", "directory")))
        for bad in (
            pod("core", ["core", "directory"]),
            pod("identity", ["identity", "directory"], ready=False),
            pod("identity", ["identity", "directory"], running="docker.io/library/postgres@sha256:" + "0" * 64),
            pod("identity", ["directory", "identity"]),
        ):
            with self.assertRaises(RuntimeError):
                talos_check.verify_pod(bad, {"w"})


class CoreUnitStateTest(unittest.TestCase):
    """Core's systemd adapter must not flap a unit on one slow health probe."""

    def settle(self):
        import ast
        source = (LAB / "core/manager.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        nodes = [n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == "settle"
                 or isinstance(n, ast.Assign) and n.targets[0].id == "GRACE"]
        scope = {}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "manager", "exec"), scope)
        return scope["settle"], scope["GRACE"]

    def test_brief_gap_keeps_the_unit_active(self):
        settle, grace = self.settle()
        active, missing = settle(False, 0, True)
        self.assertEqual((active, missing), (True, 0))
        for _ in range(grace - 1):
            active, missing = settle(active, missing, False)
            self.assertTrue(active)
        active, missing = settle(active, missing, True)
        self.assertEqual((active, missing), (True, 0))

    def test_sustained_gap_deactivates_and_return_is_immediate(self):
        settle, grace = self.settle()
        active, missing = True, 0
        for _ in range(grace):
            active, missing = settle(active, missing, False)
        self.assertFalse(active)
        active, missing = settle(active, missing, False)
        self.assertFalse(active)
        self.assertEqual(settle(active, missing, True), (True, 0))

    def test_a_unit_never_seen_stays_inactive(self):
        settle, _ = self.settle()
        self.assertEqual(settle(False, 0, False), (False, 1))
