"""The kind check must reject drift even if all pods claim readiness."""

import json
from threading import Event
import unittest
from unittest.mock import patch

from tools import kind_check as check


class KindCheckTest(unittest.TestCase):
    def make_pods(self, lab):
        self.pods = []
        self.runtime = []
        for name, roles in lab.workloads.items():
            statuses, containers = [], []
            for role in sorted(roles):
                containers.append(
                    {"name": role, "image": "lab@" + check.PIN["manifest"]}
                )
                statuses.append({"ready": True, "containerID": "containerd://" + role})
                self.runtime.append({"id": role, "imageId": check.PIN["config"]})
            self.pods.append(
                {
                    "metadata": {"name": name + "-0", "uid": name + "-uid"},
                    "spec": {"containers": containers},
                    "status": {
                        "containerStatuses": statuses,
                        "podIP": f"10.244.0.{len(self.pods) + 2}",
                    },
                }
            )

    def setUp(self):
        self.make_pods(check.GROUPED)

    def get_state(self, lab=check.GROUPED):
        with (
            patch.object(
                check.Lab, "kubectl", return_value=json.dumps({"items": self.pods})
            ),
            patch.object(check.subprocess, "run") as docker,
        ):
            docker.return_value.stdout = json.dumps({"containers": self.runtime})
            return check.get_state(lab)

    def test_matching_manifest_and_runtime(self):
        self.assertEqual(set(self.get_state()), set(check.GROUPED.workloads))

    def test_multi_verifies_containers_on_the_assigned_worker(self):
        self.make_pods(check.MULTI)
        images = {node: {} for node in check.WORKERS}
        for index, pod in enumerate(self.pods):
            node = check.WORKERS[index % 3]
            pod["spec"]["nodeName"] = node
            images[node][self.runtime[index]["id"]] = check.PIN["config"]
        with patch.object(check, "runtime_images", side_effect=images.get):
            self.assertEqual(
                set(self.get_state(check.MULTI)), set(check.MULTI.workloads)
            )
            self.pods[0]["spec"]["nodeName"] = check.WORKERS[2]
            with self.assertRaisesRegex(RuntimeError, "locked image config"):
                self.get_state(check.MULTI)
            self.pods[0]["spec"]["nodeName"] = "unexpected"
            with self.assertRaisesRegex(RuntimeError, "Unexpected node"):
                self.get_state(check.MULTI)
        for pod in self.pods:
            pod["spec"]["nodeName"] = check.WORKERS[0]
        with self.assertRaisesRegex(RuntimeError, "three workers"):
            self.get_state(check.MULTI)

    def test_multi_checks_its_own_config_and_exact_nodes(self):
        nodes = ["uos-multi-control-plane", *check.WORKERS]
        with patch.object(check.subprocess, "run") as runner:
            runner.return_value.returncode = 0
            runner.return_value.stdout = "\n".join("node/" + node for node in nodes)
            check.MULTI.check_nodes()
            args = runner.call_args.args[0]
            self.assertTrue(
                args[args.index("--kubeconfig") + 1].endswith("uos-multi.yaml")
            )
            self.assertEqual(args[args.index("--context") + 1], "kind-uos-multi")
            runner.return_value.stdout += "\nnode/extra"
            with self.assertRaisesRegex(RuntimeError, "dedicated"):
                check.MULTI.check_nodes()

    def test_wrong_running_config(self):
        self.runtime[0]["imageId"] = "different"
        with self.assertRaisesRegex(RuntimeError, "locked image config"):
            self.get_state()

    def test_missing_container_or_pod(self):
        status = self.pods[0]["status"]["containerStatuses"].pop()
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            self.get_state()
        self.pods[0]["status"]["containerStatuses"].append(status)
        self.pods.pop()
        with self.assertRaisesRegex(RuntimeError, "one pod"):
            self.get_state()

    def test_other_node_cannot_trigger_restart(self):
        for options in ([], ["--split"], ["--multi"]):
            with (
                patch.object(
                    check.Lab, "kubectl", return_value="node/other"
                ) as commands,
                patch("sys.argv", ["kind_check.py", "--replace", *options]),
                self.assertRaisesRegex(RuntimeError, "dedicated"),
            ):
                check.main()
            commands.assert_called_once_with("get", "nodes", "-o", "name")

    def test_split_requires_seven_singletons_on_separate_ips(self):
        self.make_pods(check.SPLIT)
        self.assertEqual(len(self.get_state(check.SPLIT)), 7)
        self.pods[0]["spec"]["containers"].append(self.pods[1]["spec"]["containers"][0])
        with self.assertRaisesRegex(RuntimeError, "Unexpected containers"):
            self.get_state(check.SPLIT)
        self.pods[0]["spec"]["containers"].pop()
        self.pods[0]["status"]["podIP"] = self.pods[1]["status"]["podIP"]
        with self.assertRaisesRegex(RuntimeError, "distinct pod IPs"):
            self.get_state(check.SPLIT)

    def test_split_targets_only_the_dedicated_namespace(self):
        with patch.object(check.subprocess, "run") as runner:
            runner.return_value.returncode = 0
            check.SPLIT.execute("network", "true")
            command = runner.call_args.args[0]
            self.assertEqual(command[command.index("-n") + 1], "uos-split")
            self.assertEqual(command[command.index("exec") + 1], "split-network-0")

    def test_bridge_handshake_checks_allowed_and_wrong_roles(self):
        roles = []
        with patch("builtins.print"):
            check.verify_peers(lambda role, script: roles.append(role))
        self.assertEqual(roles, ["identity", "core"])

    def test_split_rejects_stale_public_files(self):
        for consumer, filename in (
            ("network", "root.cert"),
            ("network", "jwks.json"),
            ("identity", "jwks.json"),
        ):

            def read(role, command):
                return (
                    "stale" if role == consumer and filename in command else "current"
                )

            with self.assertRaisesRegex(check.PeerUnavailable, "public file"):
                check.verify_public_files(read)

    def test_split_rpc_requires_remote_connection(self):
        # The probe must see a *new* accepted stream. An unrelated existing
        # connection and a working local socket alone are insufficient.
        connected, observed = Event(), Event()

        def execute(role, script):
            if role == "core":
                connected.set()
                self.assertTrue(observed.wait(timeout=5))
                return ""
            if connected.is_set() and not observed.is_set():
                observed.set()
                return "11\n22"
            return "11"

        check.verify_rpc(execute)
        with self.assertRaisesRegex(check.PeerUnavailable, "did not receive"):
            check.verify_rpc(lambda role, script: "11")

    def test_reconnect_waits_only_after_rollout_and_stops_at_deadline(self):
        with (
            patch.object(check, "get_state", return_value={}),
            patch.object(check.Lab, "execute"),
            patch.object(check, "verify_mongo") as tls,
            patch.object(check, "verify_public_files"),
            patch.object(check, "verify_rpc"),
            patch.object(
                check, "snapshot", side_effect=check.PeerUnavailable("offline")
            ) as sample,
            patch.object(check.time, "monotonic", side_effect=[0, 0, 0, 1, 91]),
            patch.object(check.time, "sleep") as sleep,
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(check.PeerUnavailable, "offline"):
                check.verify(check.SPLIT)
            sleep.assert_not_called()
            with self.assertRaisesRegex(check.PeerUnavailable, "offline"):
                check.verify(check.SPLIT, reconnect=True)
            self.assertEqual(tls.call_count, 2)
            self.assertEqual(sample.call_count, 3)
            sleep.assert_called_once()

    def test_split_rolls_only_one_service_at_a_time(self):
        state = {name: (name, ["old"]) for name in check.SPLIT.workloads}
        snapshots = [(state, "retained")]
        for name in check.SPLIT.workloads:
            state = {**state, name: (name + "-new", ["new"])}
            snapshots.append((state, "retained"))
        with (
            patch("sys.argv", ["kind_check.py", "--split", "--replace"]),
            patch.object(check, "verify", side_effect=snapshots),
            patch.object(check.Lab, "kubectl", autospec=True) as commands,
            patch("builtins.print"),
        ):

            def respond(lab, *args, **kwargs):
                self.assertIs(lab, check.SPLIT)
                if args[0] == "get":
                    return "node/uos-control-plane"
                if args[0] == "logs":
                    return "database system was shut down at"
                if args[0] == "wait":
                    self.assertIn("app.kubernetes.io/instance=split", args)

            commands.side_effect = respond
            check.main()
            restarts = [
                call.args[3]
                for call in commands.call_args_list
                if call.args[1:3] == ("rollout", "restart")
            ]
            self.assertEqual(
                restarts, ["statefulset/" + name for name in check.SPLIT.workloads]
            )

    def test_split_rejects_collateral_container_restart(self):
        state = {name: (name, ["old"]) for name in check.SPLIT.workloads}
        after = {
            **state,
            "split-tunnel": ("new", ["new"]),
            "split-network": ("split-network", ["new"]),
        }
        with (
            patch("sys.argv", ["kind_check.py", "--split", "--replace"]),
            patch.object(check, "verify", side_effect=[(state, "id"), (after, "id")]),
            patch.object(check.Lab, "kubectl", return_value="node/uos-control-plane"),
            patch("builtins.print"),
            self.assertRaisesRegex(RuntimeError, "different service"),
        ):
            check.main()
