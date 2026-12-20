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
            [{"name": "state", "persistentVolumeClaim": {"claimName": "state-split-db-0", "readOnly": True}}],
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
