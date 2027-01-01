"""Tools on a console whose release Flux owns and whose Secret comes from a vault."""

import base64
import errno
import json
import signal
import sys
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import checkpoint  # noqa: E402
import directory  # noqa: E402
import network11  # noqa: E402
import postgres_upgrade  # noqa: E402
import renew_certs  # noqa: E402
import talos  # noqa: E402
import vault  # noqa: E402


def helm_release(suspend=None, ns="uos-lab", name="split"):
    spec = {"releaseName": name, "targetNamespace": ns}
    if suspend is not None:
        spec["suspend"] = suspend
    return {"metadata": {"name": "uos-console", "namespace": "flux-system"}, "spec": spec}


def b64(text):
    return base64.b64encode(text.encode()).decode()


class FluxTest(unittest.TestCase):
    def allowed(self, *releases, crd="crd"):
        with patch.object(talos, "kube", lambda *a, **k: crd), patch.object(
            talos, "get", lambda *a: {"items": list(releases)}
        ):
            talos.helm_allowed("uos-lab")

    def test_refuses_only_an_active_owner(self):
        for release in (helm_release(), helm_release(False)):
            with self.assertRaisesRegex(RuntimeError, "Suspend HelmRelease flux-system/uos-console"):
                self.allowed(release)
        self.allowed(helm_release(True))
        self.allowed(helm_release(ns="uos-restore"), helm_release(name="metallb"))
        self.allowed()

    def test_a_cluster_without_flux_is_not_queried(self):
        with patch.object(talos, "kube", lambda *a, **k: ""), patch.object(
            talos, "get", side_effect=AssertionError
        ):
            talos.helm_allowed("uos-lab")

    def test_every_helm_change_checks_before_it_touches_the_console(self):
        def refuse(ns):
            raise RuntimeError("owned")

        for call in (
            lambda: postgres_upgrade.upgrade("n", "i"),
            lambda: postgres_upgrade.rollback("n"),
            lambda: network11.upgrade("n", None, "i"),
            lambda: network11.rollback("n", None),
        ):
            with patch.object(talos, "target"), patch.object(
                talos, "helm_allowed", refuse
            ), patch.object(checkpoint, "scale", side_effect=AssertionError):
                with self.assertRaisesRegex(RuntimeError, "owned"):
                    call()

    def test_chart_version_ignores_the_source_revision(self):
        version = postgres_upgrade.chart_version()
        self.assertTrue(postgres_upgrade.same_version(f"uos-direct-{version}"))
        self.assertTrue(postgres_upgrade.same_version(f"uos-direct-{version}+a5527ef00f07"))
        self.assertFalse(postgres_upgrade.same_version("uos-direct-0.0.1+a5527ef00f07"))


class CheckpointTest(unittest.TestCase):
    """Run checkpoint's real stop, copy orchestration and recovery against fake roles."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.replicas = dict.fromkeys((*checkpoint.CLAIMS, "tunnel"), 1)
        self.generation = dict.fromkeys((*self.replicas, "netdb"), 10)
        self.version = dict.fromkeys(self.generation, 100)
        self.uid = {role: role for role in self.generation}
        self.events = []
        self.faults = set()
        self.changes = {}

    def event(self, *event):
        self.events.append(event)
        if event in self.changes:
            self.changes[event]()
        if event in self.faults:
            raise RuntimeError(f"{event[0]} {event[1]}")

    def statefulset(self, ns, role):
        return {
            "metadata": {"uid": self.uid[role], "generation": self.generation[role],
                         "resourceVersion": str(self.version[role])},
            "spec": {"replicas": self.replicas[role]},
        }

    def kube(self, flag, ns, verb, *args, **kw):
        role = next(arg.split("split-")[1].removesuffix("-0") for arg in args if "split-" in arg)
        if verb == "scale":
            count = int(args[1].split("=")[1])
            self.event(verb, role, count)
            if any(arg.startswith("--resource-version=") for arg in args):
                self.assertIn(f"--current-replicas={self.replicas[role]}", args)
                if f"--resource-version={self.version[role]}" not in args:
                    raise RuntimeError("version conflict")
            self.version[role] += 1
            self.generation[role] += int(self.replicas[role] != count)
            self.replicas[role] = count
        else:
            self.assertIn(verb, ("wait", "rollout"))
            self.version[role] += 1  # status update, same spec
            self.event(verb, role)

    def pull(self, ns, pod, path):
        self.assertFalse(any(self.replicas.values()))
        self.event("copy", pod)
        path.write_bytes(pod.encode())
        return "listing"

    def capture(self, out):
        same = {"identity": ["a"], "sites": 1, "devices": 2, "admins": 3}
        with patch.object(checkpoint.talos, "target"), patch.multiple(
            checkpoint, network11=lambda ns: "netdb" in self.replicas,
            vendor=lambda ns: ("i", {}), identity=lambda ns: same, release=lambda ns: {},
            statefulset=self.statefulset, kube=self.kube, pull=self.pull,
            run_helper=lambda ns, role, image, affinity, write, action: action(role),
        ), patch.object(checkpoint.subprocess, "run", side_effect=AssertionError), patch("builtins.print"):
            checkpoint.checkpoint("n", out)

    def failed(self, message):
        out = self.root / message
        with self.assertRaisesRegex(RuntimeError, message) as error:
            self.capture(out)
        self.assertFalse((out / "manifest.json").exists())
        return error.exception

    def test_every_shutdown_step_recovers_only_acknowledged_stops_in_order(self):
        for network11 in (False, True):
            groups = checkpoint.STOP
            if network11:
                self.replicas["netdb"] = 1
                groups = groups[:-1] + (("db", "mongo", "netdb"),)
            steps = []
            for group in groups:
                steps.extend(("scale", r, 0) for r in group)
                steps.extend(("wait", r) for r in group)
            for index, fault in enumerate(steps):
                with self.subTest(network11=network11, fault=fault):
                    self.replicas = dict.fromkeys(self.replicas, 1)
                    self.events.clear()
                    self.faults = {fault}
                    out = self.root / f"{network11}-{index}"
                    with self.assertRaisesRegex(RuntimeError, " ".join(fault[:2])):
                        self.capture(out)
                    self.assertFalse((out / "manifest.json").exists())
                    self.assertTrue(all(self.replicas.values()))
                    expected = steps[:index + 1]
                    for group in reversed(groups):
                        owned = [r for r in group if ("scale", r, 0) in steps[:index]]
                        expected.extend(("scale", r, 1) for r in owned)
                        expected.extend(("rollout", r) for r in owned)
                    self.assertEqual(self.events, expected)

    def test_failed_scale_in_the_middle_of_a_group_only_recovers_acknowledged_writes(self):
        self.changes["scale", "identity", 0] = lambda: self.version.update(identity=999)
        self.failed("version conflict")
        self.assertEqual(self.events[-4:], [
            ("scale", "core", 1), ("rollout", "core"),
            ("scale", "network", 1), ("rollout", "network"),
        ])
        self.assertTrue(all(self.replicas.values()))

    def test_lost_scale_response_does_not_claim_an_ambiguous_stop(self):
        def lost():
            self.replicas["identity"] = 0
            self.generation["identity"] += 1
            raise failure

        self.changes["scale", "identity", 0] = lost
        for failure in (checkpoint.subprocess.TimeoutExpired("scale", 1), KeyboardInterrupt(), OSError()):
            with self.subTest(failure=type(failure).__name__):
                self.replicas.update(identity=2, network=1)
                out = self.root / type(failure).__name__
                with self.assertRaises(type(failure)) as error:
                    self.capture(out)
                self.assertIs(error.exception, failure)
                self.assertIn("Stop unconfirmed for identity", str(failure.__notes__))
                self.assertIn("was 2", str(failure.__notes__))
                self.assertIn("blocked: network", str(failure.__notes__))
                self.assertEqual({r for r, n in self.replicas.items() if not n}, {"identity", "network"})
                self.assertFalse((out / "manifest.json").exists())

    def test_interrupt_during_recovery_preserves_timeout_and_finishes_database_peers(self):
        for network11 in (False, True):
            if network11:
                self.replicas["netdb"] = 1
            for step in (("scale", "db", 1), ("rollout", "db")):
                with self.subTest(network11=network11, step=step):
                    self.replicas = dict.fromkeys(self.replicas, 1)
                    self.events.clear()
                    timeout = checkpoint.subprocess.TimeoutExpired("wait mongo", 320)
                    self.changes = {
                        ("wait", "mongo"): Mock(side_effect=timeout),
                        step: Mock(side_effect=KeyboardInterrupt()),
                    }
                    out = self.root / f"{network11}-{step[0]}"
                    with self.assertRaises((type(timeout), KeyboardInterrupt)) as error:
                        self.capture(out)
                    self.assertIs(error.exception, timeout)
                    self.assertIn("KeyboardInterrupt", str(timeout.__notes__))
                    self.assertIn("db", str(timeout.__notes__))
                    self.assertIn("blocked: rabbit", str(timeout.__notes__))
                    self.assertEqual(self.events[-1], ("rollout", "netdb" if network11 else "mongo"))
                    down = {r for r, n in self.replicas.items() if not n}
                    expected = {"rabbit", "tunnel", "core", "identity", "network"}
                    if step[0] == "scale":
                        expected.add("db")
                    self.assertEqual(down, expected)
                    self.assertFalse((out / "manifest.json").exists())

    def test_interrupt_after_copy_propagates_after_peer_restarts(self):
        interrupt = KeyboardInterrupt()
        self.changes["rollout", "db"] = Mock(side_effect=interrupt)
        out = self.root / "interrupted"
        with self.assertRaises(KeyboardInterrupt) as error:
            self.capture(out)
        self.assertIs(error.exception, interrupt)
        self.assertEqual(self.events[-1], ("rollout", "mongo"))
        self.assertIn("rollout db", str(interrupt.__notes__))
        self.assertIn("blocked: rabbit", str(interrupt.__notes__))
        self.assertFalse((out / "manifest.json").exists())

    def test_sigint_at_scale_return_recovers_that_role_before_stopping_another(self):
        scale = checkpoint.checked_scale

        def interrupt_after_ack(ns, role, expected, replicas):
            result = scale(ns, role, expected, replicas)
            if role == target and replicas == 0:
                signal.raise_signal(signal.SIGINT)
            return result

        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        for network11 in (False, True):
            if network11:
                self.replicas["netdb"] = 1
            for target in tuple(self.replicas):
                with self.subTest(network11=network11, role=target):
                    self.replicas = dict.fromkeys(self.replicas, 1)
                    self.events.clear()
                    out = self.root / f"{network11}-{target}"
                    with patch.object(checkpoint, "checked_scale", interrupt_after_ack):
                        with self.assertRaises(KeyboardInterrupt):
                            self.capture(out)
                    stopped = [e[1] for e in self.events if e[0] == "scale" and e[2] == 0]
                    started = [e[1] for e in self.events if e[0] == "scale" and e[2] == 1]
                    self.assertEqual(stopped[-1], target)
                    self.assertCountEqual(started, stopped)
                    self.assertTrue(all(self.replicas.values()))
                    self.assertFalse((out / "manifest.json").exists())

    def test_sigint_before_or_between_restarts_is_deferred_until_the_last_rollout(self):
        resume = checkpoint.resume

        def interrupt(ns, groups, held, changed):
            def databases():
                yield groups[-1][0]
                if between:
                    self.assertEqual(self.events[-1], ("scale", "db", 1))
                    self.assertEqual(self.replicas["db"], 1)
                    self.assertEqual(self.replicas["mongo"], 0)
                    signal.raise_signal(signal.SIGINT)
                yield from groups[-1][1:]

            if not between:
                self.assertFalse(any(self.replicas.values()))
                signal.raise_signal(signal.SIGINT)
            resume(ns, (*groups[:-1], databases()), held, changed)

        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        for network11 in (False, True):
            if network11:
                self.replicas["netdb"] = 1
            for timeout, between in ((False, False), (True, False), (False, True), (True, True)):
                with self.subTest(network11=network11, timeout=timeout, between=between):
                    self.replicas = dict.fromkeys(self.replicas, 1)
                    self.events.clear()
                    self.changes.clear()
                    out = self.root / f"{network11}-{timeout}-{between}"
                    primary = checkpoint.subprocess.TimeoutExpired("wait mongo", 320)
                    if timeout:
                        self.changes["wait", "mongo"] = Mock(side_effect=primary)
                    expected = type(primary) if timeout else KeyboardInterrupt
                    with patch.object(checkpoint, "resume", interrupt):
                        with self.assertRaises(expected) as error:
                            self.capture(out)
                    if timeout:
                        self.assertIs(error.exception, primary)
                    self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
                    self.assertTrue(all(self.replicas.values()))
                    databases = ["db", "mongo"] + (["netdb"] if network11 else [])
                    expected_roles = databases + ["rabbit", "tunnel", "core", "identity", "network"]
                    starts = [e[1] for e in self.events if e[0] == "scale" and e[2]]
                    self.assertEqual(starts, expected_roles)
                    self.assertEqual([e[1] for e in self.events if e[0] == "rollout"], expected_roles)
                    self.assertIn("SIGINT deferred until checkpoint recovery finished",
                                  str(error.exception.__notes__))
                    self.assertFalse((out / "manifest.json").exists())

    def test_wait_and_copy_remain_interruptible(self):
        def cancel(*args, **kwargs):
            signal.raise_signal(signal.SIGINT)
            self.fail("SIGINT was deferred during a wait or copy")

        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        self.changes["wait", "network"] = cancel
        with self.assertRaises(KeyboardInterrupt):
            self.capture(self.root / "wait")
        self.assertTrue(all(self.replicas.values()))
        self.assertFalse((self.root / "wait/manifest.json").exists())
        self.changes.clear()
        with patch.object(Future, "result", cancel), self.assertRaises(KeyboardInterrupt):
            self.capture(self.root / "copy")
        self.assertTrue(all(self.replicas.values()))
        self.assertFalse((self.root / "copy/manifest.json").exists())

    def test_sigint_during_worker_start_drains_the_helper_before_restart(self):
        active, release = Event(), Event()
        start, join = Thread.start, Thread.join
        workers = []

        def hold_claim():
            active.set()
            if release.wait(5):
                self.event("released", "core")

        def interrupt(thread):
            start(thread)
            workers.append(thread)
            if len(workers) == 1:
                self.assertTrue(active.wait(5))
                # The helper is running, but the executor hasn't registered its thread.
                signal.raise_signal(signal.SIGINT)

        def drain(thread):
            # Keep the claim held until shutdown actually joins this worker.
            release.set()
            join(thread)

        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        self.changes["copy", "core"] = hold_claim
        out = self.root / "submit"
        try:
            with patch.multiple(Thread, start=interrupt, join=drain):
                with self.assertRaises(KeyboardInterrupt):
                    self.capture(out)
        finally:
            # Even a regression must not leave an unregistered worker running.
            release.set()
            for worker in workers:
                worker.join(5)
        self.assertEqual([e for e in self.events if e[0] == "copy"], [("copy", "core")])
        starts = [e for e in self.events if e[0] == "scale" and e[2]]
        self.assertCountEqual([e[1] for e in starts], self.replicas)
        self.assertIn(("released", "core"), self.events[:self.events.index(starts[0])])
        self.assertFalse((out / "manifest.json").exists())

    def test_recovery_restores_the_callers_handler_before_delivering_sigint(self):
        delivered = []

        def handler(signum, frame):
            delivered.append((signal.getsignal(signum), self.events[-1]))
            raise KeyboardInterrupt

        old = signal.signal(signal.SIGINT, handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        for network11 in (False, True):
            if network11:
                self.replicas["netdb"] = 1
            for failed in (False, True):
                with self.subTest(network11=network11, mongo_failed=failed):
                    self.replicas = dict.fromkeys(self.replicas, 1)
                    self.events.clear()
                    delivered.clear()
                    interrupt = Mock(side_effect=lambda: signal.raise_signal(signal.SIGINT))
                    second = "mongo" if failed else "core"
                    self.changes = {("rollout", "db"): interrupt, ("rollout", second): interrupt}
                    self.faults = {("rollout", "mongo")} if failed else set()
                    out = self.root / f"{network11}-{failed}"
                    with self.assertRaises(RuntimeError if failed else KeyboardInterrupt) as error:
                        self.capture(out)
                    self.assertEqual(interrupt.call_count, 2)
                    self.assertIn("SIGINT", str(error.exception.__notes__))
                    self.assertIs(signal.getsignal(signal.SIGINT), handler)
                    if failed:
                        self.assertIn("rollout mongo", str(error.exception))
                        self.assertIn("blocked: rabbit=1, tunnel=1, core=1, identity=1, network=1",
                                      str(error.exception))
                        down = {r for r, n in self.replicas.items() if not n}
                        self.assertEqual(down, {"rabbit", "tunnel", "core", "identity", "network"})
                        last = "netdb" if network11 else "mongo"
                    else:
                        self.assertTrue(all(self.replicas.values()))
                        last = "network"
                    self.assertEqual(delivered, [(handler, ("rollout", last))])
                    self.assertFalse((out / "manifest.json").exists())

    def test_recovery_from_a_worker_needs_no_signal_handler(self):
        self.faults = {("wait", "mongo")}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(self.failed, "wait mongo").result()
        self.assertTrue(all(self.replicas.values()))

    def test_disk_full_never_publishes_a_partial_manifest(self):
        write = Path.write_text

        def disk_full(path, data):
            write(path, data[:9])
            raise OSError(errno.ENOSPC, "disk full")

        out = self.root / "full"
        with patch.object(Path, "write_text", disk_full), self.assertRaises(OSError) as error:
            self.capture(out)
        self.assertEqual(error.exception.errno, errno.ENOSPC)
        self.assertEqual({p.name for p in out.iterdir()}, {f"{r}.tar" for r in checkpoint.CLAIMS})

    def test_copy_failure_restores_previous_counts_and_leaves_stopped_roles_alone(self):
        self.replicas.update(tunnel=0, identity=2)
        self.faults = {("copy", "core")}
        before = self.replicas.copy()
        self.failed("copy core")
        self.assertEqual(self.replicas, before)
        self.assertFalse(any(e[0] == "scale" and e[1] == "tunnel" for e in self.events))

    def test_restart_error_preserves_copy_failure_and_reports_only_blocked_restarts(self):
        self.replicas.update(tunnel=0, identity=2)
        self.faults = {("copy", "core"), ("rollout", "db")}
        error = self.failed("copy core")
        message = checkpoint.failure_message(error)
        self.assertIn("rollout db", message)
        self.assertIn("blocked: rabbit=1, core=1, identity=2, network=1", message)
        self.assertEqual(self.events[-1], ("rollout", "mongo"))
        self.assertFalse(any(e[0] == "scale" and e[1] == "tunnel" for e in self.events))

    def test_restart_checks_the_group_again_after_the_last_peer_rolls_out(self):
        self.changes["rollout", "identity"] = lambda: self.replicas.update(core=0)
        self.faults = {("wait", "identity")}
        error = self.failed("wait identity")
        self.assertIn("core changed during restart", str(error.__notes__))
        self.assertIn("blocked: network=1", str(error.__notes__))
        self.assertEqual(self.events[-1], ("rollout", "identity"))

    def test_an_earlier_database_change_during_identity_rollout_blocks_network(self):
        self.replicas["netdb"] = 1
        self.changes["rollout", "identity"] = lambda: self.replicas.update(netdb=0)
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.replicas = dict.fromkeys(self.replicas, 1)
                self.events.clear()
                self.faults = {("wait", "netdb")} if interrupted else set()
                error = self.failed("wait netdb" if interrupted else "recovery failed")
                message = checkpoint.failure_message(error)
                self.assertIn("netdb changed during restart", message)
                self.assertIn("blocked: network=1", message)
                self.assertEqual(self.events[-1], ("rollout", "identity"))
                self.assertEqual(self.replicas["network"], 0)

    def test_one_shot_groups_recheck_even_a_pre_stopped_database(self):
        resume = checkpoint.resume

        def restart(ns, groups, held, changed):
            resume(ns, tuple(iter(group) for group in groups), held, changed)

        self.replicas.update(netdb=0, identity=2)
        self.changes["rollout", "rabbit"] = lambda: self.uid.update(netdb="replacement")
        with patch.object(checkpoint, "resume", restart):
            error = self.failed("netdb changed during restart")
        self.assertIn("blocked: tunnel=1, core=1, identity=2, network=1", str(error))
        self.assertEqual(self.events[-1], ("rollout", "rabbit"))
        self.assertFalse(any(e[0] == "scale" and e[1] == "netdb" for e in self.events))

    def test_lost_progress_output_is_not_a_failed_rollout(self):
        def progress(event, *args, **kwargs):
            if event == "started":
                raise BrokenPipeError("closed output")

        self.faults = {("wait", "mongo")}
        with patch.object(checkpoint, "print", progress, create=True):
            error = self.failed("wait mongo")
        self.assertIn("closed output", str(error.__notes__))
        self.assertEqual(self.events[-1], ("rollout", "network"))
        self.assertTrue(all(self.replicas.values()))

    def test_concurrent_stop_during_shutdown_is_not_ours(self):
        self.changes["wait", "network"] = lambda: self.replicas.update(core=0)
        error = self.failed("core changed before scaling")
        self.assertIn("blocked: network=1", str(error.__notes__))
        self.assertEqual({r for r, n in self.replicas.items() if not n}, {"core", "network"})
        self.assertFalse(any(e[0] == "scale" and e[1] == "core" for e in self.events))

    def test_failed_wait_preserves_a_concurrent_restart_and_reports_both_errors(self):
        self.faults = {("wait", "core")}
        self.changes["wait", "core"] = lambda: self.replicas.update(network=3)
        error = self.failed("wait core")
        self.assertIn("restart network", str(error.__notes__))
        self.assertEqual(self.replicas["network"], 3)
        self.assertNotIn(("scale", "network", 1), self.events)
        self.assertTrue(all(self.replicas.values()))

    def test_a_change_during_the_copy_discards_it_and_still_restarts_safe_peers(self):
        self.changes["copy", "mongo"] = lambda: self.uid.update(db="replacement")
        error = self.failed("Discard this checkpoint")
        self.assertIn("restart db", str(error.__notes__))
        self.assertIn("blocked: rabbit=1, tunnel=1, core=1, identity=1, network=1", str(error.__notes__))
        self.assertEqual({r for r, n in self.replicas.items() if n}, {"mongo"})

    def test_a_new_generation_prevents_restart_even_at_the_expected_count(self):
        self.changes["copy", "mongo"] = lambda: self.generation.update(identity=50)
        error = self.failed("Discard this checkpoint")
        self.assertIn("restart identity", str(error.__notes__))
        self.assertIn("blocked: network=1", str(error.__notes__))
        self.assertEqual({r for r, n in self.replicas.items() if not n}, {"identity", "network"})

    def test_a_role_scaled_back_up_is_refused(self):
        self.changes["wait", "mongo"] = lambda: self.replicas.update(db=3)
        self.failed("not stopped")
        self.assertFalse(any(e[0] == "copy" for e in self.events))
        self.assertEqual(self.replicas["db"], 3)
        self.assertEqual(self.events[-1], ("rollout", "mongo"))

    def test_an_edit_during_rollout_invalidates_the_copy(self):
        self.changes["rollout", "network"] = lambda: self.replicas.update(core=2)
        self.failed("changed during restart")
        self.assertEqual(self.replicas["core"], 2)

    def test_restart_conflict_and_peer_failure_both_block_the_next_group(self):
        self.changes["scale", "db", 1] = lambda: self.version.update(db=999)
        self.faults = {("rollout", "mongo")}
        error = self.failed("recovery failed")
        self.assertIn("version conflict", str(error))
        self.assertIn("rollout mongo", str(error))
        self.assertNotIn(("rollout", "db"), self.events)
        self.assertIn("blocked: rabbit=1, tunnel=1, core=1, identity=1, network=1", str(error))
        self.assertEqual(self.events[-1], ("rollout", "mongo"))
        self.assertEqual({r for r, n in self.replicas.items() if n}, {"mongo"})

    def test_an_untouched_console_passes_the_guard(self):
        for network11 in (False, True):
            if network11:
                self.replicas["netdb"] = 1
            self.events.clear()
            out = self.root / str(network11)
            self.capture(out)
            manifest = json.loads((out / "manifest.json").read_text())
            self.assertEqual(set(manifest["claims"]), set(self.replicas) - {"tunnel"})
            checkpoint.verify_archives(out, manifest)
            self.assertTrue(all(n == 1 for n in self.replicas.values()))
            expected = ["db", "mongo"] + (["netdb"] if network11 else [])
            expected += ["rabbit", "tunnel", "core", "identity", "network"]
            self.assertEqual([e[1] for e in self.events if e[0] == "rollout"], expected)


class VaultTest(unittest.TestCase):
    SECRET = {
        "metadata": {"name": "uos-auth", "ownerReferences": [{"kind": "ExternalSecret", "name": "uos-auth"}]},
        "data": {"core": b64("pw"), "ca.crt": b64("old\n")},
    }

    def setUp(self):
        self.documents = {"passwords": {"core": "pw"}, "certificates": {"ca.crt": "old\n"}}
        self.puts = []

    def call(self, url, bearer, body=None):
        self.assertTrue(url.startswith("https://example.vault.azure.net/secrets/"))
        name = url.split("/secrets/")[1].split("?")[0]
        if body:
            self.puts.append(name)
            self.documents[name] = json.loads(body["value"])
        return {"value": json.dumps(self.documents[name])}

    def get(self, kind, *_):
        if kind == "externalsecret":
            return {"spec": {"secretStoreRef": {"name": "s"}, "dataFrom": [
                {"extract": {"key": k}} for k in ("passwords", "certificates")]}}
        if kind == "secretstore":
            return {"spec": {"provider": {"azurekv": {"vaultUrl": "https://example.vault.azure.net/"}}}}
        merged = {k: v for d in self.documents.values() for k, v in d.items()}
        return {"data": {k: b64(v) for k, v in merged.items()}}

    def save(self, changes):
        with patch.object(vault, "call", self.call), patch.object(vault, "token", lambda: "t"), \
                patch.object(talos, "get", self.get), patch.object(talos, "kube") as kube:
            vault.save("n", self.SECRET, changes)
        return kube

    def test_writes_only_the_document_that_changed(self):
        kube = self.save({"ca.crt": b64("new\n"), "core": b64("pw")})
        self.assertEqual(self.puts, ["certificates"])
        self.assertEqual(self.documents["certificates"], {"ca.crt": "new\n"})
        self.assertIn("annotate", kube.call_args.args)

    def test_refuses_an_unknown_key_or_an_oversized_document(self):
        for changes in ({"other": b64("x")}, {"ca.crt": b64("x" * vault.LIMIT)}):
            with self.assertRaises(RuntimeError):
                self.save(changes)
        self.assertEqual(self.puts, [])

    def test_only_external_secrets_ownership_counts(self):
        self.assertEqual(vault.owner(self.SECRET), "uos-auth")
        self.assertIsNone(vault.owner({"metadata": {}}))

    def test_password_tools_refuse_a_managed_secret(self):
        with patch.object(talos, "target"), patch.object(talos, "get", lambda *a: self.SECRET), \
                patch.object(network11, "PACKAGES", {}):
            for prepare in (lambda: directory.prepare("n"), lambda: network11.prepare("n", None)):
                with self.assertRaisesRegex(RuntimeError, "to the vault instead"):
                    prepare()


class RenewTest(unittest.TestCase):
    def renew(self, owned):
        keys = [*renew_certs.CERTS, *renew_certs.PASSWORDS, *renew_certs.OPTIONAL]
        current = {"type": "Opaque", "data": {k: b64("old " + k) for k in keys},
                   "metadata": {"resourceVersion": "7"}}
        if owned:
            current["metadata"]["ownerReferences"] = [{"kind": "ExternalSecret", "name": "uos-auth"}]
        new = {k: b64("new " + k) for k in renew_certs.CERTS}
        with patch.object(sys, "argv", ["x", "--namespace", "n"]), \
                patch.object(talos, "target"), patch.object(talos, "get", lambda *a: current), \
                patch.multiple(checkpoint, identity=lambda ns: {}, stop=lambda ns: None, start=lambda ns: None), \
                patch.multiple(renew_certs, issue=lambda ns, days: new, expiry=lambda ns: {}), \
                patch.object(talos, "kube") as kube, patch.object(vault, "save") as save:
            renew_certs.main()
        return kube, save, new, current

    def test_a_vault_owned_secret_is_renewed_in_the_vault(self):
        kube, save, new, current = self.renew(True)
        save.assert_called_once_with("n", current, new)
        kube.assert_not_called()

    def test_a_plain_secret_keeps_all_four_passwords(self):
        kube, save, new, current = self.renew(False)
        save.assert_not_called()
        data = kube.call_args.kwargs["obj"]["data"]
        for key in ("core", "ulp", "directory", "network"):
            self.assertEqual(data[key], current["data"][key])
        self.assertEqual(data["ca.crt"], new["ca.crt"])


if __name__ == "__main__":
    unittest.main()
