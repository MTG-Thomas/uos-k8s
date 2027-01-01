"""Inspect a local Linux x64 UOS installer without executing or unpacking its rootfs."""

import argparse
import difflib
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
from urllib.request import urlopen
import zipfile

LOCK = Path(__file__).resolve().parents[1] / "charts/uos/release.json"
FEED = (
    "https://fw-update.ubnt.com/api/firmware?"
    "filter=eq~~product~~unifi-os-server&filter=eq~~platform~~linux-x64&limit=200"
)
CDN = "https://fw-download.ubnt.com/data/unifi-os-server/"
WATCH = re.compile(
    r"root/uos-entrypoint\.sh|etc/default/(unifi|postgresql/.*)|"
    r"usr/sbin/(unifi-.*-service-helper|pg-cluster-(setup|upgrade)|uos-rabbitmq-gen-certs-wrapper|"
    r"ubnt-dpkg-restore)|usr/share/(unifi/gen-certs\.sh|unifi-core/app/hooks/pre-start|"
    r"unifi-core/http/(site-setup\.uosserver|shared-post-setup-server|site-local-ip)\.conf|"
    r"postgresql/apply-uos-server-conf)|"
    r"(usr/lib|etc)/systemd/system/(unifi|uos-|ulp-|ucs-|uid-|ubnt-dpkg-|"
    r"postgresql|nginx|rabbitmq|fluent-bit-audit)[^/]*\.service(?:\.d/[^/]+\.conf)?"
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def releases(payload):
    rows = []
    for r in payload["_embedded"]["firmware"]:
        if (r["product"], r["platform"], r["channel"]) != (
            "unifi-os-server",
            "linux-x64",
            "release",
        ):
            continue
        url = r["_links"]["data"]["href"]
        require(
            url.startswith(CDN)
            and re.fullmatch(r"v\d+\.\d+\.\d+", r["version"])
            and re.fullmatch("[0-9a-f]{64}", r["sha256_checksum"]),
            "unexpected release record",
        )
        rows.append(
            dict(
                version=r["version"][1:],
                sha256=r["sha256_checksum"],
                bytes=r["file_size"],
                url=url,
                id=r["id"],
            )
        )
    require(rows, "empty release feed")
    return sorted(
        rows, key=lambda r: tuple(map(int, r["version"].split("."))), reverse=True
    )


def checksum(source):
    return hashlib.file_digest(source, "sha256").hexdigest()


def read_small(archive, member, limit=4 << 20):
    require(
        member.isfile() and member.size <= limit,
        f"unexpected metadata member {member.name}",
    )
    return archive.extractfile(member).read()


def packages(status):
    result = {}
    for record in status.decode().split("\n\n"):
        fields = dict(re.findall(r"^(Package|Status|Version): (.*)$", record, re.M))
        if fields.get("Status") == "install ok installed" and re.match(
            r"^(unifi|uos|ulp-go|ucs-agent|uid-agent|ui-rabbitmq|mongodb-server$|"
            r"postgresql-\d+$|nginx$|systemd$|ubnt-tools$)",
            fields["Package"],
        ):
            result[fields["Package"]] = fields["Version"]
    return result


def inventory(layer, report):
    # Never extract filesystem paths or follow links. Hash watched files in layer order.
    with (
        gzip.GzipFile(fileobj=layer) as raw,
        tarfile.open(fileobj=raw, mode="r:", stream=True) as fs,
    ):
        for item in fs:
            name = item.name.removeprefix("./")
            if name in {
                "etc/apt/sources.list.d/.wh.debian.sources",
                "usr/sbin/.wh.policy-rc.d",
            }:
                continue  # 6.0.24 removes two base files outside the watched paths.
            if "/.wh." in name or name.startswith(".wh."):
                raise ValueError(f"layer deletion requires overlay review: {name}")
            if name == "var/lib/dpkg/status":
                report["packages"] = packages(read_small(fs, item))
            elif (
                name.startswith("etc/systemd/system/")
                and ".wants/" in name
                and item.issym()
            ):
                report["enabled"][name.split("system/", 1)[1]] = item.linkname
            elif (
                WATCH.fullmatch(name)
                or name == "usr/lib/systemd/system/uos-cgl-group.conf"
            ):
                report["relations"].pop(name, None)
                if item.isfile():
                    data = read_small(fs, item)
                    report["files"][name] = hashlib.sha256(data).hexdigest()
                    if name.endswith(".service") or ".service.d/" in name:
                        # Direct edges for study. These are not a systemd transaction.
                        relations = {}
                        for key, value in re.findall(
                            r"^(After|Before|Wants|Requires)[ \t]*=[ \t]*(.*)$",
                            data.decode().replace("\\\n", " "),
                            re.M,
                        ):
                            for target in value.split():
                                if target.endswith(".service"):
                                    relations.setdefault(key, []).append(target)
                        if relations:
                            report["relations"][name] = relations
                elif item.issym():
                    report["files"][name] = "link:" + item.linkname
        # Consume the gzip trailer too, checking its CRC.
        while raw.read(1 << 20):
            pass


def image_report(path):
    with tarfile.open(path, "r:") as image:
        members = image.getmembers()
        require(len({m.name for m in members}) == len(members), "duplicate tar entry")

        def blob(desc):
            digest = desc["digest"]
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "invalid digest")
            entry = image.getmember("blobs/" + digest.replace(":", "/"))
            require(
                entry.isfile()
                and entry.size == desc["size"]
                and "sha256:" + checksum(image.extractfile(entry)) == digest,
                f"size or SHA-256 mismatch for {digest}",
            )
            return entry

        index = json.loads(read_small(image, image.getmember("index.json")))
        (root,) = index["manifests"]
        manifest = json.loads(read_small(image, blob(root)))
        config = json.loads(read_small(image, blob(manifest["config"])))
        require(
            (config["os"], config["architecture"]) == ("linux", "amd64"),
            "wrong platform",
        )
        details = config["config"]
        require(
            details["Cmd"] == ["/root/uos-entrypoint.sh"]
            and not details.get("Entrypoint"),
            "image startup changed, review bootstrap",
        )
        report = dict(
            manifest=root["digest"],
            config=manifest["config"]["digest"],
            layers=[layer["digest"] for layer in manifest["layers"]],
            command=details["Cmd"],
            enabled={},
            files={},
            relations={},
        )
        for layer in manifest["layers"]:
            inventory(image.extractfile(blob(layer)), report)
        require("packages" in report, "incomplete UOS image: missing var/lib/dpkg/status")
        require(
            "root/uos-entrypoint.sh" in report["files"]
            and "unifi" in report["packages"],
            "incomplete UOS image",
        )
        return report


def inspect(source, release, image):
    require(source.stat().st_size == release["bytes"], "wrong installer size")
    with source.open("rb") as f:
        require(checksum(f) == release["sha256"], "installer SHA-256 mismatch")
        with zipfile.ZipFile(f) as z:
            require(len(set(z.namelist())) == len(z.namelist()), "duplicate ZIP entry")
            require(
                z.getinfo("image.tar").file_size <= 4 << 30, "unexpected image size"
            )
            with z.open("image.tar") as payload, image.open("xb") as out:
                shutil.copyfileobj(payload, out, length=1 << 20)
            report = image_report(image)
            report["release"] = release
            report["installerMembers"] = sorted(z.namelist())
            for key in ("portmap", "mounts"):
                report[key] = json.loads(z.read(key + ".json"))
    with image.open("rb") as f:
        report["archiveSha256"] = checksum(f)
    return report


def formatted(data):
    return json.dumps(data, sort_keys=True, indent=2) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "latest", help="compare the vendor's stable x64 feed with the pin"
    )
    candidate = commands.add_parser(
        "candidate", help="print a proposed lock for a vendor release"
    )
    candidate.add_argument("installer", type=Path)
    candidate.add_argument(
        "--version", required=True, help="exact numeric version, e.g. 6.0.24"
    )
    verify = commands.add_parser(
        "verify", help="verify against the committed lock offline"
    )
    verify.add_argument("installer", type=Path)
    verify.add_argument(
        "--export", type=Path, help="write image.tar only after all checks pass"
    )
    args = parser.parse_args()
    if args.command in ("latest", "candidate"):
        with urlopen(FEED, timeout=30) as response:
            rows = releases(json.load(response))
        if args.command == "latest":
            print(formatted(rows[0]), end="")
            return 0 if rows[0] == json.loads(LOCK.read_text())["release"] else 2
        (release,) = [row for row in rows if row["version"] == args.version]
    else:
        locked = json.loads(LOCK.read_text())
        release = locked["release"]

    export = getattr(args, "export", None)
    if export:
        require(not export.exists(), f"refusing to overwrite {export}")
        export.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=export.parent if export else None) as tmp:
        archive = Path(tmp) / "image.tar"
        report = inspect(args.installer, release, archive)
        if args.command == "candidate":
            print(formatted(report), end="")
            return 0
        if report != locked:
            print(
                "".join(
                    difflib.unified_diff(
                        formatted(locked).splitlines(True),
                        formatted(report).splitlines(True),
                        "locked",
                        "observed",
                    )
                ),
                end="",
            )
            raise ValueError("release contract changed")
        if export:
            export.hardlink_to(archive)
        print(f"Verified Linux amd64 {release['version']} {report['manifest']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        ValueError,
        KeyError,
        OSError,
        tarfile.TarError,
        zipfile.BadZipFile,
        EOFError,
    ) as exc:
        raise SystemExit(f"uos: {exc}") from exc
