"""Safety and evidence checks for the dedicated multi-worker lab."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import yaml

from tools import kind_recovery as drill

ROOT = Path(__file__).resolve().parents[1]
VALUES = ROOT / "kind/multi-values.yaml"


class WorkerTest(unittest.TestCase):
    def test_multi_placement_is_soft_and_covers_every_link(self):
        nodes = yaml.safe_load(VALUES.read_text())["preferredNodes"]
        with patch("builtins.print"):
            self.assertTrue(drill.report(nodes))
            self.assertFalse(drill.report({**nodes, "identity": nodes["core"]}))
        self.assertEqual(set(nodes.values()), set(drill.WORKERS))
        output = subprocess.check_output(
            [
                "helm",
                "template",
                "split",
                str(ROOT / "lab"),
                "--kube-version",
                "1.37.0",
                "-f",
                str(VALUES),
            ],
            text=True,
        )
        checked = set()
        for doc in yaml.safe_load_all(output):
            if doc["kind"] != "StatefulSet":
                continue
            component = doc["metadata"]["name"].removeprefix("split-")
            spec = doc["spec"]["template"]["spec"]
            self.assertNotIn("nodeName", spec)
            self.assertNotIn("kubernetes.io/hostname", spec["nodeSelector"])
            affinity = spec["affinity"]["nodeAffinity"]
            self.assertNotIn("requiredDuringSchedulingIgnoredDuringExecution", affinity)
            preferred = affinity["preferredDuringSchedulingIgnoredDuringExecution"]
            self.assertEqual(
                preferred[0]["preference"]["matchExpressions"],
                [
                    {
                        "key": "kubernetes.io/hostname",
                        "operator": "In",
                        "values": [nodes[component]],
                    }
                ],
            )
            checked.add(component)
        self.assertEqual(checked, set(nodes))

    def test_detects_lost_volume_or_peer_restart(self):
        before = {"a": ("1", ["old"]), "b": ("2", ["old"])}
        after = {**before, "a": ("3", ["new"])}
        original = before, "identity", "volumes"
        drill.check_recovery(original, (after, "identity", "volumes"), {"a"})
        with self.assertRaisesRegex(RuntimeError, "storage"):
            drill.check_recovery(original, (after, "identity", "other"), {"a"})
        after["b"] = ("2", ["new"])
        with self.assertRaisesRegex(RuntimeError, "peer"):
            drill.check_recovery(original, (after, "identity", "volumes"), {"a"})

    def test_uncordon_on_failed_movement(self):
        with (
            patch.object(drill, "kubectl", return_value="") as command,
            patch.object(drill, "restart", side_effect=RuntimeError("failed")),
            patch.object(drill, "await_rollout"),
            patch.object(drill, "inventory", return_value={"tunnel": drill.WORKERS[0]}),
            patch("builtins.print"),
            self.assertRaisesRegex(RuntimeError, "failed"),
        ):
            drill.evacuate(
                None, {"tunnel": drill.WORKERS[0], "rabbit": drill.WORKERS[0]}
            )
        command.assert_called_with("uncordon", drill.WORKERS[0])

    def test_lost_cordon_response_still_restores_scheduling(self):
        node = drill.WORKERS[0]
        with (
            patch.object(
                drill, "kubectl", side_effect=["", TimeoutError(), ""]
            ) as command,
            patch.object(drill, "await_rollout"),
            patch.object(drill, "inventory", return_value={"tunnel": node}),
            patch("builtins.print"),
            self.assertRaises(TimeoutError),
        ):
            drill.evacuate(None, {"rabbit": node, "tunnel": node})
        command.assert_called_with("uncordon", node)

    def test_broker_can_be_pending_during_tunnel_cleanup(self):
        home, away = drill.WORKERS[:2]

        def pods(worker):
            return json.dumps(
                {
                    "items": [
                        {
                            "metadata": {
                                "labels": {"app.kubernetes.io/component": "rabbit"}
                            },
                            "spec": {},
                        },
                        {
                            "metadata": {
                                "labels": {"app.kubernetes.io/component": "tunnel"}
                            },
                            "spec": {"nodeName": worker},
                        },
                    ]
                }
            )

        def command(*args):
            if args[:2] == ("get", "pods"):
                return pods(next(locations))
            return ""

        locations = iter([away, away, home])
        with (
            patch.object(drill, "kubectl", side_effect=command),
            patch.object(drill, "await_rollout"),
            patch.object(drill, "restart") as restart,
            patch.object(
                drill,
                "recovered",
                return_value=({"split-rabbit": ("uid", [])}, None, None),
            ),
            patch.object(
                drill, "check_storage_block", side_effect=RuntimeError("broker blocked")
            ),
            patch("builtins.print"),
            self.assertRaisesRegex(RuntimeError, "broker blocked"),
        ):
            drill.evacuate(None, {"rabbit": home, "tunnel": home})
        self.assertEqual(
            [call.args[0] for call in restart.call_args_list],
            ["tunnel", "rabbit", "tunnel"],
        )

    def test_only_the_disposable_worker_can_be_paused(self):
        other = {"metadata": {"namespace": "elsewhere", "name": "database"}}
        with (
            patch.object(
                drill, "docker", return_value="uos-multi worker true false"
            ) as docker,
            patch.object(drill, "kubectl", return_value=json.dumps({"items": [other]})),
            self.assertRaisesRegex(RuntimeError, "Unrelated"),
        ):
            drill.interrupt(
                None, {"identity": drill.WORKERS[1], "mongo": drill.WORKERS[1]}
            )
        self.assertNotIn("pause", [call.args[0] for call in docker.call_args_list])

    def test_unpause_even_on_failed_observation(self):
        with (
            patch.object(
                drill,
                "docker",
                side_effect=["uos-multi worker true false", "", "true", ""],
            ) as docker,
            patch.object(
                drill,
                "kubectl",
                side_effect=['{"items":[]}', "True", RuntimeError("failed")],
            ),
            patch("builtins.print"),
            self.assertRaisesRegex(RuntimeError, "failed"),
        ):
            drill.interrupt(
                None, {"identity": drill.WORKERS[1], "mongo": drill.WORKERS[1]}
            )
        docker.assert_called_with("unpause", drill.WORKERS[1])

    def test_eviction_requires_both_original_writers(self):
        previous = {name: (name, []) for name in ("split-identity", "split-mongo")}
        items = [
            {
                "metadata": {"name": name + "-0", "uid": name},
                "spec": {"nodeName": drill.WORKERS[1]},
                "status": {},
            }
            for name in previous
        ]
        items[0]["metadata"]["deletionTimestamp"] = "pending"
        first = json.dumps({"items": items})
        items[1]["metadata"]["deletionTimestamp"] = "pending"
        both = json.dumps({"items": items})
        items[1]["metadata"]["uid"] = "other"
        changed = json.dumps({"items": items})
        with (
            patch.object(drill, "kubectl", side_effect=[first, both, changed]),
            patch.object(drill.time, "sleep") as sleep,
            patch("builtins.print"),
        ):
            drill.wait_for_evictions((previous, None, None), drill.time.monotonic())
            sleep.assert_called_once()
            with self.assertRaisesRegex(RuntimeError, "Writer changed"):
                drill.wait_for_evictions((previous, None, None), drill.time.monotonic())

    def test_sustained_timeout_unpauses_worker(self):
        with (
            patch.object(
                drill,
                "docker",
                side_effect=["uos-multi worker true false", "", "true", ""],
            ) as docker,
            patch.object(drill, "kubectl", side_effect=['{"items":[]}', "True", ""]),
            patch.object(drill.MULTI.__class__, "execute", return_value="000"),
            patch.object(drill, "wait_for_evictions", side_effect=TimeoutError()),
            patch("builtins.print"),
            self.assertRaises(TimeoutError),
        ):
            drill.interrupt(
                None,
                {"identity": drill.WORKERS[1], "mongo": drill.WORKERS[1]},
                sustained=True,
            )
        docker.assert_called_with("unpause", drill.WORKERS[1])
