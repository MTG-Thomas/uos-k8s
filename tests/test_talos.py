import copy
import json
import subprocess
import unittest
from unittest.mock import patch

import yaml

from tools import talos, talos_check


class TalosTest(unittest.TestCase):
    def test_console_modes_keep_the_same_identity_and_network_checks(self):
        class Captured(RuntimeError):
            pass

        def capture(configured):
            commands = {}

            def execute(role, command):
                commands[role] = command
                if role == "network":
                    raise Captured()
                return ""

            with self.assertRaises(Captured):
                talos_check.check.snapshot(execute, **configured)
            return commands

        fresh = capture({})
        enrolled = capture({"configured": True})
        self.assertIn('.deviceState == "notSetup"', fresh["core"])
        self.assertIn(".isSetup == false", fresh["core"])
        self.assertIn("/proxy/network/status", fresh["core"])
        self.assertIn('.deviceState == "setup"', enrolled["core"])
        self.assertIn(".isSetup == true", enrolled["core"])
        self.assertNotIn("/proxy/network/status", enrolled["core"])
        for scripts in (fresh, enrolled):
            self.assertIn("cmp - /data/uos_uuid", scripts["core"])
            self.assertIn(".db_connected", scripts["core"])
            self.assertIn("bash /lab/ready.sh", scripts["network"])
        self.assertEqual(fresh["network"], enrolled["network"])

    @classmethod
    def setUpClass(cls):
        out = subprocess.check_output(
            [
                "helm",
                "template",
                "split",
                str(talos.ROOT / "lab"),
                "-f",
                str(talos.ROOT / "talos/values.yaml"),
                "--namespace",
                "uos-lab",
                "--kube-version",
                "1.36.8",
                "--set-string",
                f"repository={talos_check.REPO},imagePullSecrets[0].name=uos-pull",
            ],
            text=True,
        )
        cls.objects = list(yaml.safe_load_all(out))
        cls.workloads = {
            o["metadata"]["name"].removeprefix("split-"): o["spec"]
            for o in cls.objects
            if o["kind"] == "StatefulSet"
        }

    def test_talos_layout(self):
        self.assertEqual(len(self.objects), 22)
        self.assertEqual(set(self.workloads), talos_check.ROLES)
        self.assertEqual(set(talos.SIZES), talos_check.ROLES - {"tunnel"})
        self.assertEqual(
            sum(int(x.removesuffix("Gi")) for x in talos.SIZES.values()), 7
        )
        for role, spec in self.workloads.items():
            pod = spec["template"]["spec"]
            self.assertEqual(pod["imagePullSecrets"], [{"name": "uos-pull"}])
            self.assertNotIn("tolerations", pod)
            self.assertEqual(
                pod["topologySpreadConstraints"][0]["topologyKey"], talos.HOST
            )
            terms = pod["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"]
            self.assertEqual(len(terms), 1)
            self.assertEqual(
                terms[0]["matchExpressions"],
                [
                    {"key": talos.DISK, "operator": "In", "values": ["true"]},
                    {"key": talos.POOL, "operator": "NotIn", "values": ["ci"]},
                    {
                        "key": "node-role.kubernetes.io/control-plane",
                        "operator": "DoesNotExist",
                    },
                ],
            )
            if role == "tunnel":
                self.assertNotIn("volumeClaimTemplates", spec)
                continue
            claim = spec["volumeClaimTemplates"][0]["spec"]
            self.assertEqual(claim["storageClassName"], talos.SC)
            self.assertEqual(claim["accessModes"], ["ReadWriteOnce"])
            self.assertEqual(
                claim["resources"]["requests"]["storage"], talos.SIZES[role]
            )

    def test_identity_and_runtime(self):
        pod = copy.deepcopy(self.workloads["identity"]["template"])
        pod["metadata"].update(name="split-identity-0", uid="uid")
        pod["spec"]["nodeName"] = "worker"
        pod["spec"]["volumes"].append(
            {"persistentVolumeClaim": {"claimName": talos.CLAIM}}
        )
        image = pod["spec"]["containers"][0]["image"]
        pod["status"] = {
            "podIP": "10.0.0.1",
            "containerStatuses": [
                {"name": "identity", "ready": True, "imageID": image, "containerID": "id"}
            ],
        }
        self.assertEqual(talos_check.verify_pod(pod, {"worker"})[0], "identity")
        with self.assertRaises(RuntimeError):
            talos_check.verify_pod(pod, {"other"})
        pod["status"]["containerStatuses"][0]["imageID"] = "wrong"
        with self.assertRaises(RuntimeError):
            talos_check.verify_pod(pod, {"worker"})

    def test_one_copy_is_enough_only_when_asked(self):
        nodes = {
            "items": [
                {"metadata": {"name": n, "labels": {talos.ZONE: z}}}
                for n, z in (("a", "east"), ("b", "west"), ("c", "west"))
            ]
        }

        def ok(robustness, running, copies):
            volume = {
                "status": {
                    "state": "attached",
                    "currentNodeID": "a",
                    "robustness": robustness,
                },
                "spec": {"numberOfReplicas": 2},
            }
            replicas = {
                "items": [
                    {
                        "spec": {"volumeName": "v", "nodeID": n},
                        "status": {"currentState": "running"},
                    }
                    for n in running
                ]
            }
            seen = {"nodes": nodes, "volumes.longhorn.io": volume}
            clock = iter((0, 0, 301))
            with (
                patch.object(talos, "get", lambda kind, *_: seen.get(kind, replicas)),
                patch.object(talos.time, "monotonic", lambda: next(clock)),
                patch.object(talos.time, "sleep"),
            ):
                try:
                    talos.verify_volume("v", "a", copies)
                except RuntimeError:
                    return False
            return True

        self.assertTrue(ok("healthy", "ab", 2))
        self.assertTrue(ok("healthy", "ab", 1))
        self.assertTrue(ok("degraded", "a", 1))
        self.assertFalse(ok("degraded", "a", 2))
        self.assertFalse(ok("degraded", "", 1))
        self.assertFalse(ok("faulted", "a", 1))
        self.assertFalse(ok("healthy", "bc", 2))

    def test_wrong_cluster(self):
        with (
            patch.object(talos, "get", return_value={"metadata": {"uid": "other"}}),
            patch.object(talos, "create") as create,
        ):
            with self.assertRaisesRegex(RuntimeError, "Wrong cluster"):
                talos.network()
            create.assert_not_called()

    def test_retained_binding_checks(self):
        pvc = {
            "metadata": {"uid": "test"},
            "status": {"phase": "Bound"},
            "spec": {"volumeName": "pvc-test", "storageClassName": talos.SC},
        }
        pv = {
            "metadata": {
                "annotations": {"pv.kubernetes.io/provisioned-by": "driver.longhorn.io"}
            },
            "spec": {
                "claimRef": {"namespace": talos.NS, "name": talos.CLAIM, "uid": "test"},
                "persistentVolumeReclaimPolicy": "Retain",
                "capacity": {"storage": "1Gi"},
                "csi": {"driver": "driver.longhorn.io", "volumeHandle": "pvc-test"},
            },
        }
        with patch.object(talos, "get", side_effect=[pvc, pv]):
            self.assertEqual(talos.binding(talos.CLAIM, "test"), "pvc-test")
        for bad in ("Delete", "Recycle"):
            pv["spec"]["persistentVolumeReclaimPolicy"] = bad
            with (
                patch.object(talos, "get", side_effect=[pvc, pv]),
                self.assertRaises(RuntimeError),
            ):
                talos.binding(talos.CLAIM, "test")
        with (
            patch.object(talos, "get", return_value=pvc),
            self.assertRaises(RuntimeError),
        ):
            talos.binding(talos.CLAIM, "wrong")

    def test_probe_restrictions(self):
        p = talos.pod("test", "client", "worker", "pass")
        self.assertFalse(p["spec"]["automountServiceAccountToken"])
        self.assertTrue(p["spec"]["securityContext"]["runAsNonRoot"])
        self.assertNotIn("secret", json.dumps(p))
        self.assertEqual(
            p["spec"]["containers"][0]["securityContext"]["capabilities"]["drop"],
            ["ALL"],
        )
