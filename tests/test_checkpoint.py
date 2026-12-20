import io
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import checkpoint  # noqa: E402


def write(path, entries, order=None):
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as archive:
        for name, data, mode, mtime in entries if order is None else [entries[i] for i in order]:
            info = tarfile.TarInfo(name)
            info.mode, info.mtime, info.uid, info.gid = mode, mtime, 999, 999
            if data is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))


ENTRIES = [
    (".", None, 0o755, 1.5),
    ("./pg", None, 0o700, 2.25),
    ("./pg/PG_VERSION", b"14\n", 0o600, 3.125),
]


class ListingTest(unittest.TestCase):
    def listing(self, entries, order=None):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.tar"
            write(path, entries, order)
            return checkpoint.listing(path)

    def test_member_order_does_not_matter(self):
        self.assertEqual(self.listing(ENTRIES), self.listing(ENTRIES, order=[2, 0, 1]))

    def test_content_mode_and_time_matter(self):
        base = self.listing(ENTRIES)
        for changed in (
            (*ENTRIES[:2], ("./pg/PG_VERSION", b"16\n", 0o600, 3.125)),
            (*ENTRIES[:2], ("./pg/PG_VERSION", b"14\n", 0o644, 3.125)),
            (*ENTRIES[:2], ("./pg/PG_VERSION", b"14\n", 0o600, 4.0)),
            ENTRIES[:2],
        ):
            self.assertNotEqual(base, self.listing(list(changed)))


class HelperTest(unittest.TestCase):
    def test_helper_mounts_only_its_claim(self):
        pod = checkpoint.helper("uos-lab", "db", "img@sha256:x", {"a": 1}, write=False)
        spec = pod["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertEqual(
            spec["volumes"],
            [
                {"name": "state", "persistentVolumeClaim": {"claimName": "state-split-db-0", "readOnly": True}},
                {"name": "spool", "emptyDir": {"sizeLimit": "4Gi"}},
            ],
        )
        security = spec["containers"][0]["securityContext"]
        self.assertFalse(security["allowPrivilegeEscalation"])
        self.assertEqual(security["capabilities"]["drop"], ["ALL"])

    def test_stop_order_covers_every_role_once(self):
        roles = [r for group in checkpoint.STOP for r in group]
        self.assertEqual(sorted(roles), sorted([*checkpoint.CLAIMS, "tunnel"]))
        self.assertEqual(checkpoint.STOP[0], ("network",))


if __name__ == "__main__":
    unittest.main()


class FakeBlobs:
    """Stands in for `az storage blob` with an in-memory container."""

    def __init__(self):
        self.blobs, self.uploads = {}, []

    def __call__(self, verb, *args, timeout=3600):
        opts = dict(zip(args[::2], args[1::2]))
        if verb == "list":
            prefix = opts["--prefix"]
            return checkpoint.json.dumps([
                {"name": name, "properties": {"contentLength": len(data)}, "metadata": meta}
                for name, (data, meta) in self.blobs.items() if name.startswith(prefix)
            ])
        if verb == "upload":
            name = opts["--name"]
            assert opts["--overwrite"] == "false" and name not in self.blobs
            key, value = opts["--metadata"].split("=", 1)
            self.blobs[name] = (Path(opts["--file"]).read_bytes(), {key: value})
            self.uploads.append(name.split("/", 1)[1])
            return "{}"
        if verb == "download":
            Path(opts["--file"]).write_bytes(self.blobs[opts["--name"]][0])
            return "{}"
        raise AssertionError(verb)


class OffsiteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "20261220T000000Z"
        self.folder.mkdir()
        claims = {}
        for role in checkpoint.CLAIMS:
            path = self.folder / f"{role}.tar"
            path.write_bytes(role.encode() * 100)
            claims[role] = {"bytes": path.stat().st_size, "sha256": checkpoint.sha256(path)}
        (self.folder / "manifest.json").write_text(checkpoint.json.dumps({"claims": claims}))
        self.fake = FakeBlobs()
        self.real, checkpoint.az = checkpoint.az, self.fake

    def tearDown(self):
        checkpoint.az = self.real
        self.tmp.cleanup()

    def test_upload_sends_manifest_last_then_round_trips(self):
        checkpoint.upload(self.folder)
        self.assertEqual(self.fake.uploads[-1], "manifest.json")
        self.assertEqual(len(self.fake.uploads), len(checkpoint.CLAIMS) + 1)
        checkpoint.upload(self.folder)  # an identical copy is left alone
        self.assertEqual(len(self.fake.uploads), len(checkpoint.CLAIMS) + 1)
        out = Path(self.tmp.name) / "restored"
        checkpoint.download(self.folder.name, out)
        for path in self.folder.iterdir():
            self.assertEqual((out / path.name).read_bytes(), path.read_bytes())

    def test_upload_refuses_a_changed_archive(self):
        (self.folder / "db.tar").write_bytes(b"tampered")
        with self.assertRaisesRegex(RuntimeError, "no longer matches"):
            checkpoint.upload(self.folder)
        self.assertEqual(self.fake.uploads, [])

    def test_download_needs_a_complete_copy(self):
        checkpoint.upload(self.folder)
        del self.fake.blobs[f"{self.folder.name}/manifest.json"]
        with self.assertRaisesRegex(RuntimeError, "No complete"):
            checkpoint.download(self.folder.name, Path(self.tmp.name) / "partial")


class PullRetryTest(unittest.TestCase):
    """A fake helper holding a spooled archive, with a flaky exec stream."""

    def run_pull(self, data, faults, attempts=5, chunk=4096):
        import hashlib

        calls = []

        def flaky(ns, pod, *cmd, **kw):
            calls.append(cmd[0])
            fault = faults.pop(0) if faults else None
            if fault == "drop":
                raise checkpoint.subprocess.CalledProcessError(1, "kubectl exec")
            if cmd[0] == "sh":
                out = f"{len(data)}\n{hashlib.sha256(data).hexdigest()}  /spool/state.tar\n"
                return checkpoint.subprocess.CompletedProcess(cmd, 0, out.encode())
            skip = int(next(c for c in cmd if c.startswith("skip=")).split("=")[1])
            piece = data[skip * chunk:(skip + 1) * chunk]
            if fault == "short":
                piece = piece[:-1]
            if fault == "flip":
                piece = bytes([piece[0] ^ 1]) + piece[1:]
            return checkpoint.subprocess.CompletedProcess(cmd, 0, piece)

        with TemporaryDirectory() as tmp:
            from unittest.mock import patch

            path = Path(tmp) / "x.tar"
            with patch.object(checkpoint, "exec_in", flaky), patch.object(
                checkpoint.time, "sleep", lambda s: None
            ), patch.object(checkpoint, "CHUNK", chunk), patch("builtins.print"):
                entries = checkpoint.pull("ns", "checkpoint-db", path, attempts=attempts)
                return path.read_bytes(), entries, calls

    def archive(self):
        with TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.tar"
            write(good, [("a", b"x" * 4096, 0o644, 1), ("b", b"y" * 9000, 0o644, 1)])
            return good.read_bytes(), checkpoint.listing(good)

    def test_drops_and_short_reads_are_retried_per_chunk(self):
        data, listing = self.archive()
        got, entries, calls = self.run_pull(data, ["drop", None, "short", None, "drop"])
        self.assertEqual(got, data)
        self.assertEqual(entries, listing)
        self.assertEqual(calls.count("sh"), 2)

    def test_gives_up_after_the_attempts(self):
        data, _ = self.archive()
        with self.assertRaisesRegex(RuntimeError, "checkpoint-db failed"):
            self.run_pull(data, [None, "short", "short"], attempts=2)

    def test_a_silently_corrupted_copy_is_refused(self):
        data, _ = self.archive()
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            self.run_pull(data, [None, "flip"])

    def test_spool_runs_tar_once_and_renames_atomically(self):
        script = []

        def fake(ns, pod, *cmd, **kw):
            script.append(cmd[2])
            return checkpoint.subprocess.CompletedProcess(cmd, 0, b"10\n" + b"a" * 64 + b"  x\n")

        from unittest.mock import patch

        with patch.object(checkpoint, "exec_in", fake):
            self.assertEqual(checkpoint.spool("ns", "p", 1), (10, "a" * 64))
        self.assertIn("test -s /spool/state.tar ||", script[0])
        self.assertIn('mv "$part" /spool/state.tar', script[0])


class InClusterReleaseTest(unittest.TestCase):
    def run_with(self, meta):
        from unittest.mock import patch

        with patch.object(checkpoint.talos, "IN_CLUSTER", True), patch.object(
            checkpoint, "statefulset", lambda ns, role: {"metadata": meta}
        ):
            return checkpoint.release("uos-lab")

    def test_records_the_helm_owner_without_a_chart_label(self):
        meta = {
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {"meta.helm.sh/release-name": checkpoint.RELEASE},
        }
        self.assertEqual(self.run_with(meta), {"revision": None, "chart": None})

    def test_refuses_a_console_from_another_release(self):
        meta = {
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {"meta.helm.sh/release-name": "other"},
        }
        with self.assertRaises(RuntimeError):
            self.run_with(meta)
