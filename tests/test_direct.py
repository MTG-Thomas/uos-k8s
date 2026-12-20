"""Ensure the lab packages the same entrypoints exercised by direct.py."""

import json
from pathlib import Path
import subprocess
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / "lab"
LOCK = json.loads((ROOT / "charts/uos/release.json").read_text())
OPTIONS = ["--kube-version", "1.35.0"]
REPO = "registry.example.test:5000/study/uos"
AUTH = "credentials=study-auth"


def helm(*values):
    return subprocess.run(
        ["helm", "template", "study", str(LAB), *OPTIONS, "--set", ",".join(values)],
        text=True,
        capture_output=True,
    )


class DirectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = helm(f"repository={REPO}", AUTH)
        if result.returncode:
            raise RuntimeError(result.stderr)
        cls.docs = list(yaml.safe_load_all(result.stdout))
        cls.resources = {d["metadata"]["name"] + ":" + d["kind"]: d for d in cls.docs}
        cls.compose = yaml.safe_load((LAB / "compose.yaml").read_text())

    def pod(self, key):
        sts = self.resources[f"study-{key}:StatefulSet"]["spec"]
        self.assertEqual(sts["replicas"], 1)
        self.assertEqual(len(sts["volumeClaimTemplates"]), 1)
        return sts["template"]["spec"]

    def test_pin_and_launchers(self):
        pin = LOCK["release"]["version"]
        self.assertEqual(
            yaml.safe_load((LAB / "Chart.yaml").read_text())["appVersion"], pin
        )
        packaged = self.resources["study-scripts:ConfigMap"]["data"]
        services = self.compose["services"]
        for name in ("app", "db", "mongo"):
            pod = self.pod(name)
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertTrue(
                {"hostNetwork", "hostPID", "runtimeClassName"}.isdisjoint(pod)
            )
            volumes = {v["name"]: v for v in pod["volumes"]}
            self.assertTrue(all("hostPath" not in v for v in volumes.values()))
            for volume in volumes.values():
                for item in volume.get("configMap", {}).get("items", []):
                    source = LAB / item["key"].replace("-", "/", 1)
                    self.assertEqual(
                        packaged[item["key"]].strip(), source.read_text().strip()
                    )
            for container in pod["containers"]:
                role = container["name"]
                self.assertEqual(container["image"], REPO + "@" + LOCK["manifest"])
                self.assertIn("readinessProbe", container)
                self.assertEqual(container["command"], services[role]["entrypoint"])
                self.assertFalse(container.get("securityContext", {}).get("privileged"))
                mounts = {v["name"]: v for v in container["volumeMounts"]}
                scripts = next(m for m in mounts.values() if m["mountPath"] == "/lab")
                self.assertNotIn("subPath", scripts)
                script = Path(container["command"][1]).name
                files = volumes[scripts["name"]]["configMap"]["items"]
                self.assertIn(script, [item["path"] for item in files])
                if role in ("core", "identity"):
                    self.assertEqual(services[role]["environment"]["APP_VERSION"], pin)
                    self.assertEqual(
                        dict((v["name"], v["value"]) for v in container["env"])[
                            "APP_VERSION"
                        ],
                        pin,
                    )

    def test_boundaries(self):
        self.assertEqual(len(self.docs), 10)
        services = self.compose["services"]
        self.assertTrue(self.compose["networks"]["default"]["internal"])
        self.assertEqual(services["pod"]["entrypoint"], ["/bin/sleep", "infinity"])
        for role, service in services.items():
            self.assertFalse(service.get("ports"))
            self.assertEqual(service["pull_policy"], "never")
            if role not in ("pod", "db", "mongo", "certificates"):
                self.assertEqual(service["network_mode"], "service:pod")
        self.assertEqual(services["certificates"]["network_mode"], "none")
        self.assertNotIn("network_mode", services["mongo"])
        self.assertEqual(
            [c["name"] for c in self.pod("mongo")["containers"]], ["mongo"]
        )
        self.assertEqual([c["name"] for c in self.pod("db")["containers"]], ["db"])
        app = self.pod("app")
        self.assertEqual(
            {c["name"] for c in app["containers"]},
            {"core", "identity", "network", "tunnel", "rabbit"},
        )
        for c in app["containers"]:
            creds = {
                m["name"] for m in c["volumeMounts"] if m["name"].endswith("-auth")
            }
            self.assertEqual(
                creds,
                {"core": {"core-auth"}, "identity": {"ulp-auth"}}.get(c["name"], set()),
            )
            self.assertEqual(
                any(m["name"] == "mongo-tls" for m in c["volumeMounts"]),
                c["name"] == "tunnel",
            )
        for name, identity in (("app", "client.pem"), ("mongo", "server.pem")):
            tls = next(
                v["secret"]
                for v in self.pod(name)["volumes"]
                if v["name"] == "mongo-tls"
            )
            self.assertEqual({i["key"] for i in tls["items"]}, {"ca.crt", identity})
            self.assertEqual(tls["defaultMode"], 0o400)
        for name in ("app", "db", "mongo"):
            svc = self.resources[f"study-{name}:Service"]["spec"]
            self.assertEqual(svc["clusterIP"], "None")
            policy = self.resources[f"study-{name}:NetworkPolicy"]["spec"]
            self.assertEqual(policy["podSelector"]["matchLabels"], svc["selector"])
            self.assertEqual(policy["policyTypes"], ["Ingress", "Egress"])
        self.assertEqual(
            self.resources["study-app:NetworkPolicy"]["spec"]["ingress"], []
        )
        self.assertEqual(self.resources["study-db:NetworkPolicy"]["spec"]["egress"], [])

    def test_postgres_disconnects_clients_before_shutdown(self):
        db = self.pod("db")["containers"][0]
        command = db["lifecycle"]["preStop"]["exec"]["command"]
        self.assertEqual(command[:2], ["/bin/bash", "-ec"])
        self.assertIn("[[ $version =~ ^(14|16)$ ]]", command[2])
        self.assertIn(
            'exec runuser -u postgres -- "/usr/lib/postgresql/$version/bin/pg_ctl"'
            " -D /pg/main stop -m fast -W",
            command[2],
        )
        self.assertEqual(self.compose["services"]["db"]["stop_signal"], "SIGINT")

    def test_require_private_inputs(self):
        for args in [
            (AUTH,),
            (f"repository={REPO}",),
            (f"repository={REPO}:latest", AUTH),
        ]:
            with self.subTest(args=args):
                self.assertNotEqual(helm(*args).returncode, 0)
