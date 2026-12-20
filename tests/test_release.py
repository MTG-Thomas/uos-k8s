import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import zipfile

from tools import uos


def tar(entries):
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w") as archive:
        for name, data in entries.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return result.getvalue()


OVERRIDE = "usr/lib/systemd/system/unifi.service.d/unifi-mongodb.conf"


def installer(path, arch="amd64", corrupt=False):
    blobs = {}

    def store(data):
        key = hashlib.sha256(data).hexdigest()
        blobs["blobs/sha256/" + key] = data
        return dict(digest="sha256:" + key, size=len(data))

    config = store(
        json.dumps(
            dict(
                os="linux",
                architecture=arch,
                config=dict(Cmd=["/root/uos-entrypoint.sh"]),
            )
        ).encode()
    )
    layer = store(
        gzip.compress(
            tar(
                {
                    "root/uos-entrypoint.sh": b"exit 99",
                    "var/lib/dpkg/status": b"Package: unifi\nStatus: install ok installed\nVersion: 1.2\n",
                    OVERRIDE: b"[Unit]\nRequires=unifi-mongodb.service\n",
                }
            )
        )
    )
    if corrupt:
        key = "blobs/" + layer["digest"].replace(":", "/")
        blobs[key] = b"?" * layer["size"]
    root = store(json.dumps(dict(config=config, layers=[layer])).encode())
    blobs["index.json"] = json.dumps(dict(manifests=[root])).encode()
    path.write_bytes(b"\x7fELF")
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("image.tar", tar(blobs))
        z.writestr("portmap.json", "{}")
        z.writestr("mounts.json", "{}")
    return dict(
        version="1.2.3",
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        bytes=path.stat().st_size,
    )


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.path = self.base / "installer"
        self.image = self.base / "image.tar"

    def test_wrong_installer_digest_stops_before_export(self):
        release = installer(self.path)
        release["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "installer SHA-256"):
            uos.inspect(self.path, release, self.image)
        self.assertFalse(self.image.exists())

    def test_inner_layer_mismatch(self):
        with self.assertRaisesRegex(ValueError, "size or SHA-256"):
            uos.inspect(self.path, installer(self.path, corrupt=True), self.image)

    def test_architecture_change(self):
        with self.assertRaisesRegex(ValueError, "wrong platform"):
            uos.inspect(self.path, installer(self.path, arch="arm64"), self.image)

    def test_rejected_contract_does_not_publish(self):
        report = uos.inspect(self.path, installer(self.path), self.base / "tmp.tar")
        self.assertIn(OVERRIDE, report["files"])
        self.assertEqual(
            report["relations"][OVERRIDE]["Requires"], ["unifi-mongodb.service"]
        )
        self.assertEqual(report["packages"], {"unifi": "1.2"})
        lock = self.base / "lock.json"
        command = ["uos", "verify", str(self.path), "--export", str(self.image)]
        with (
            mock.patch.object(uos, "LOCK", lock),
            mock.patch.object(sys, "argv", command),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            lock.write_text(uos.formatted(dict(report, mounts={"NEW": "/elsewhere"})))
            with self.assertRaisesRegex(ValueError, "contract changed"):
                uos.main()
            self.assertFalse(self.image.exists())
            lock.write_text(uos.formatted(report))
            self.assertEqual(uos.main(), 0)
            self.assertEqual(
                self.image.read_bytes(), (self.base / "tmp.tar").read_bytes()
            )
            with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
                uos.main()

    def test_feed_is_filtered_and_numerically_sorted(self):
        def row(version, channel="release", arch="linux-x64"):
            return dict(
                version=version,
                product="unifi-os-server",
                platform=arch,
                channel=channel,
                id="xyz",
                sha256_checksum="1" * 64,
                file_size=100,
                _links={"data": {"href": uos.CDN + "test"}},
            )

        rows = [
            row("v6.0.9"),
            row("v7.1.0", "beta"),
            row("v7.0.0", arch="linux-arm64"),
            row("v6.0.11"),
        ]
        result = uos.releases({"_embedded": {"firmware": rows}})
        self.assertEqual([r["version"] for r in result], ["6.0.11", "6.0.9"])
