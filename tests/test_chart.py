import json
from pathlib import Path
import subprocess
import unittest

import yaml

CHART = Path(__file__).resolve().parents[1] / "charts/uos"
PIN = json.loads((CHART / "release.json").read_text())
REPO = "registry.example.test:5000/team/uos"


def render(*options, valid=True):
    p = subprocess.run(
        ["helm", "template", "lab", str(CHART), "--kube-version", "1.36.0", *options],
        capture_output=True,
        text=True,
    )
    if (p.returncode == 0) != valid:
        raise AssertionError(p.stderr or "unexpectedly rendered invalid values")
    if valid:
        return list(yaml.safe_load_all(p.stdout))


class ChartTest(unittest.TestCase):
    def setUp(self):
        self.docs = render("--set", "image.repository=" + REPO)
        (self.sts,) = [d["spec"] for d in self.docs if d["kind"] == "StatefulSet"]
        self.pod = self.sts["template"]["spec"]
        (self.app,) = self.pod["containers"]

    def test_single_writer(self):
        self.assertEqual(self.sts["replicas"], 1)
        self.assertEqual(self.sts["updateStrategy"]["type"], "OnDelete")
        (claim,) = self.sts["volumeClaimTemplates"]
        self.assertEqual(claim["spec"]["accessModes"], ["ReadWriteOncePod"])
        (seed,) = self.pod["initContainers"]
        self.assertEqual(seed["image"], self.app["image"])
        self.assertEqual(self.app["image"], REPO + "@" + PIN["manifest"])
        self.assertEqual(self.pod["nodeSelector"]["kubernetes.io/arch"], "amd64")
        self.assertIn("exec /root/uos-entrypoint.sh", self.app["command"][-1])
        (version,) = [v["value"] for v in self.app["env"] if v["name"] == "APP_VERSION"]
        self.assertEqual(version, PIN["release"]["version"])
        paths = {
            m["mountPath"] for m in self.app["volumeMounts"] if m["name"] == "state"
        }
        self.assertTrue(
            {"/data", "/persistent", "/srv", "/var/log", "/var/lib/rabbitmq"} <= paths
        )
        for group in PIN["mounts"].values():
            self.assertTrue(set(group.values()) <= paths)

    def test_isolation(self):
        self.assertFalse(self.pod["hostUsers"])
        self.assertFalse(self.pod["automountServiceAccountToken"])
        self.assertEqual(self.pod["runtimeClassName"], "sysbox-runc")
        self.assertFalse(any("hostPath" in v for v in self.pod["volumes"]))
        for c in self.pod["containers"] + self.pod["initContainers"]:
            self.assertFalse(c.get("securityContext", {}).get("privileged", False))
        self.assertFalse(self.pod.get("hostNetwork"))
        # The post-setup HTTP virtual host redirects all requests to HTTPS.
        for probe in ["startupProbe", "readinessProbe"]:
            check = self.app[probe]["exec"]["command"][-1]
            self.assertIn("https://127.0.0.1/api/ping", check)
            self.assertIn("= 200", check)
        self.assertIn(
            "unifi-core.service", self.app["readinessProbe"]["exec"]["command"][-1]
        )

    def test_routes(self):
        peer, service = sorted(
            [d for d in self.docs if d["kind"] == "Service"],
            key=lambda d: len(d["spec"]["ports"]),
        )
        self.assertEqual(peer["metadata"]["name"], self.sts["serviceName"])
        self.assertEqual(peer["spec"]["clusterIP"], "None")
        self.assertEqual(service["spec"]["type"], "ClusterIP")
        ports = {(443, "TCP"), (8080, "TCP"), (3478, "UDP")}
        targets = {
            p["name"]: (p["containerPort"], p.get("protocol", "TCP"))
            for p in self.app["ports"]
        }
        for svc in [peer, service]:
            self.assertEqual(
                svc["spec"]["selector"], self.sts["selector"]["matchLabels"]
            )
            for p in svc["spec"]["ports"]:
                self.assertEqual(
                    targets[p["targetPort"]], (p["port"], p.get("protocol", "TCP"))
                )
        self.assertEqual(set(targets.values()), ports)
        self.assertEqual(len(service["spec"]["ports"]), 3)
        (policy,) = [d["spec"] for d in self.docs if d["kind"] == "NetworkPolicy"]
        self.assertEqual(policy["podSelector"], self.sts["selector"])
        (rule,) = policy["ingress"]
        self.assertEqual(rule["from"], [{"podSelector": {}}])
        self.assertEqual({(p["port"], p["protocol"]) for p in rule["ports"]}, ports)

    def test_overrides(self):
        docs = render(
            "--set",
            "image.repository=" + REPO,
            "--set",
            "storage.className=lab-csi",
            "--set",
            "image.pullSecrets[0]=mirror",
        )
        (sts,) = [d["spec"] for d in docs if d["kind"] == "StatefulSet"]
        self.assertEqual(
            sts["template"]["spec"]["imagePullSecrets"], [{"name": "mirror"}]
        )
        self.assertEqual(
            sts["volumeClaimTemplates"][0]["spec"]["storageClassName"], "lab-csi"
        )

    def test_bad_values_fail(self):
        render(valid=False)
        for invalid in [
            "replicas=2",
            "image.repository=repo/uos:latest",
            "runtimeClassName=",
            "privileged=true",
            "storage.size=0Gi",
            "image.tag=latest",
        ]:
            with self.subTest(invalid=invalid):
                render(
                    "--set", "image.repository=" + REPO, "--set", invalid, valid=False
                )
