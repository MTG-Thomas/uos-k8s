"""Take a consistent offline checkpoint of the split console, or restore one.

checkpoint: stop the seven roles in dependency order, copy each of the six
claims as a numeric-owner tar archive to a local directory, then start the
roles again and compare console identities. The archives hold database
passwords, private keys and console identity. Keep them out of Git.

restore: create an isolated namespace with default-deny, copy the release's
two Secrets, write the archives into new claims and install the same chart.
The restored console has no route to Site Manager, devices or the tunnel.
"""

import argparse
import datetime as dt
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__:
    from . import talos, talos_check
    from .direct import snapshot
else:
    import talos
    import talos_check
    from direct import snapshot

RELEASE = "split"
CLAIMS = ("core", "identity", "network", "rabbit", "db", "mongo")
# Stop consumers before what they depend on. Start in reverse.
STOP = (("network",), ("core", "identity"), ("tunnel",), ("rabbit",), ("db", "mongo"))
SECRETS = ("uos-auth", "uos-pull")
CHART = talos.ROOT / "lab"
# The node assigns SELinux labels. They are not part of the console state.
SELINUX = "SCHILY.xattr.security.selinux"
TAR = [
    "tar",
    "-C",
    "/state",
    "--numeric-owner",
    "--format=posix",
    "--xattrs",
    "--xattrs-exclude=security.selinux",
    "--acls",
]


def kube(*args, **kw):
    return talos.kube(*args, **kw)


def statefulset(ns, role):
    return talos.get("statefulset", "-n", ns, f"{RELEASE}-{role}")


def scale(ns, role, replicas):
    kube("-n", ns, "scale", f"statefulset/{RELEASE}-{role}", f"--replicas={replicas}")


def stop(ns):
    for group in STOP:
        for role in group:
            scale(ns, role, 0)
        for role in group:
            kube(
                "-n",
                ns,
                "wait",
                "--for=delete",
                f"pod/{RELEASE}-{role}-0",
                "--timeout=300s",
                timeout=320,
            )
        print("stopped", ",".join(group), flush=True)


def start(ns):
    for group in reversed(STOP):
        for role in group:
            scale(ns, role, 1)
        for role in group:
            kube(
                "-n",
                ns,
                "rollout",
                "status",
                f"statefulset/{RELEASE}-{role}",
                "--timeout=900s",
                timeout=920,
            )
        print("started", ",".join(group), flush=True)


def helper(ns, role, image, affinity, write):
    claim = f"state-{RELEASE}-{role}-0"
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": f"checkpoint-{role}",
            "namespace": ns,
            "labels": {"app.kubernetes.io/name": "uos-checkpoint"},
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": 5,
            "imagePullSecrets": [{"name": "uos-pull"}],
            "affinity": affinity,
            "containers": [
                {
                    "name": "tar",
                    "image": image,
                    "command": ["sleep", "3600"],
                    # Root keeps numeric owners and modes; nothing else is granted.
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "seccompProfile": {"type": "RuntimeDefault"},
                        "capabilities": {
                            "drop": ["ALL"],
                            "add": [
                                "CHOWN",
                                "DAC_OVERRIDE",
                                "FOWNER",
                                "FSETID",
                                "SETFCAP",
                            ],
                        },
                    },
                    "volumeMounts": [
                        {"name": "state", "mountPath": "/state", "readOnly": not write}
                    ],
                }
            ],
            "volumes": [
                {
                    "name": "state",
                    "persistentVolumeClaim": {
                        "claimName": claim,
                        "readOnly": not write,
                    },
                }
            ],
        },
    }


def run_helper(ns, role, image, affinity, write, action):
    name = f"checkpoint-{role}"
    kube("create", "-f", "-", obj=helper(ns, role, image, affinity, write))
    try:
        kube(
            "-n",
            ns,
            "wait",
            "--for=condition=Ready",
            f"pod/{name}",
            "--timeout=300s",
            timeout=320,
        )
        return action(name)
    finally:
        kube(
            "-n",
            ns,
            "delete",
            "pod",
            name,
            "--wait=true",
            "--timeout=120s",
            timeout=140,
        )


def exec_in(ns, pod, *cmd, stdin=None, stdout=subprocess.PIPE, timeout=900):
    return subprocess.run(
        [*talos.K, "-n", ns, "exec", *(["-i"] if stdin else []), pod, "--", *cmd],
        stdin=stdin,
        stdout=stdout,
        check=True,
        timeout=timeout,
    )


def listing(path):
    """Digest of every archived entry: name, type, mode, owner, file mtime, link and content.

    Directory mtimes are left out. They change whenever an entry is added.
    """
    entries = []
    with tarfile.open(path, "r:") as archive:
        for m in archive:
            content = ""
            if m.isfile():
                digest = hashlib.sha256()
                with archive.extractfile(m) as f:
                    for block in iter(lambda: f.read(1 << 20), b""):
                        digest.update(block)
                content = digest.hexdigest()
            name = m.name.removeprefix("./").rstrip("/")
            entries.append(
                json.dumps(
                    [
                        name,
                        m.type.decode(),
                        m.mode,
                        m.uid,
                        m.gid,
                        None if m.isdir() else round(m.mtime, 6),
                        m.linkname,
                        content,
                        sorted(
                            (k, v)
                            for k, v in m.pax_headers.items()
                            if k.startswith("SCHILY.xattr.") and k != SELINUX
                        ),
                    ]
                )
            )
    return hashlib.sha256("\n".join(sorted(entries)).encode()).hexdigest()


def pull(ns, pod, path):
    with open(path, "wb") as f:
        exec_in(ns, pod, *TAR, "-cpf", "-", ".", stdout=f)


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def executor(ns):
    def execute(role, script):
        return kube(
            "-n",
            ns,
            "exec",
            f"{RELEASE}-{role}-0",
            "-c",
            role,
            "--",
            "/bin/bash",
            "-ec",
            script,
            timeout=120,
        )

    return execute


def counts(ns):
    out = executor(ns)(
        "tunnel",
        'mongo 127.0.0.1:27117/ace --quiet --eval \'print(db.site.count() + " " + db.device.count() + " " + db.admin.count())\'',
    ).split()
    return dict(zip(("sites", "devices", "admins"), map(int, out)))


def identity(ns, configured=True, attempts=6):
    """Private fingerprints of Core, Network, broker root and PostgreSQL cluster, plus counts.

    Retries while a just-started console settles.
    """
    for attempt in range(attempts):
        try:
            core, network, broker, pg = snapshot(executor(ns), configured=configured)
            return {"identity": [core, network, broker, pg], **counts(ns)}
        except subprocess.SubprocessError:
            if attempt == attempts - 1:
                raise
            time.sleep(20)


def release(ns):
    rows = json.loads(
        subprocess.run(
            [
                "helm",
                "--kube-context",
                talos.CONTEXT,
                "-n",
                ns,
                "list",
                "--filter",
                f"^{RELEASE}$",
                "-o",
                "json",
            ],
            stdout=subprocess.PIPE,
            check=True,
            text=True,
        ).stdout
    )
    talos.require(
        len(rows) == 1 and rows[0]["status"] == "deployed", "Release is not deployed"
    )
    return {"revision": int(rows[0]["revision"]), "chart": rows[0]["chart"]}


def now():
    return dt.datetime.now(dt.timezone.utc)


def checkpoint(ns, out):
    talos.target()
    out.mkdir(parents=True, exist_ok=False)
    db = statefulset(ns, "db")["spec"]["template"]["spec"]
    image, affinity = db["containers"][0]["image"], db["affinity"]
    talos.require(
        image.startswith(talos_check.REPO + "@sha256:"),
        "Unexpected image",
    )
    before = identity(ns)
    manifest = {
        "namespace": ns,
        "release": RELEASE,
        "image": image,
        "helm": release(ns),
        "started": now().isoformat(),
        "claims": {},
    }
    t0 = time.monotonic()
    stop(ns)
    stopped = time.monotonic()
    try:

        def copy(role):
            path = out / f"{role}.tar"
            run_helper(
                ns, role, image, affinity, False, lambda pod: pull(ns, pod, path)
            )
            entry = {
                "listing": listing(path),
                "bytes": path.stat().st_size,
                "sha256": sha256(path),
            }
            print("copied", role, entry["bytes"], "bytes", flush=True)
            return entry

        with ThreadPoolExecutor(len(CLAIMS)) as pool:
            manifest["claims"] = dict(zip(CLAIMS, pool.map(copy, CLAIMS)))
    finally:
        copied = time.monotonic()
        start(ns)
    after = identity(ns)
    manifest.update(
        finished=now().isoformat(),
        offline_seconds=round(time.monotonic() - t0),
        copy_seconds=round(copied - stopped),
        counts={k: before[k] for k in ("sites", "devices", "admins")},
        identity_sha256=hashlib.sha256(
            json.dumps(before["identity"]).encode()
        ).hexdigest(),
        listing_format="tar-entries-v3",
    )
    talos.require(
        before == after, "Console identity or counts changed across the checkpoint"
    )
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(
        "PASS checkpoint", out, "offline", manifest["offline_seconds"], "s", flush=True
    )


def namespace(ns, source):
    labels = talos.get("namespace", source)["metadata"]["labels"]
    labels = {k: v for k, v in labels.items() if k != "kubernetes.io/metadata.name"}
    labels["uos.example.org/restore-of"] = source
    kube(
        "create",
        "-f",
        "-",
        obj={
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": ns, "labels": labels},
        },
    )
    deny = talos.get("networkpolicy", "-n", source, "default-deny")
    talos.require(
        deny["spec"].get("podSelector") == {}
        and sorted(deny["spec"]["policyTypes"]) == ["Egress", "Ingress"]
        and not deny["spec"].get("ingress")
        and not deny["spec"].get("egress"),
        "Source default-deny is not a plain deny",
    )
    kube(
        "create",
        "-f",
        "-",
        obj={
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "default-deny", "namespace": ns},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
        },
    )
    for name in SECRETS:
        secret = talos.get("secret", "-n", source, name)
        kube(
            "create",
            "-f",
            "-",
            obj={
                "apiVersion": "v1",
                "kind": "Secret",
                "type": secret["type"],
                "metadata": {"name": name, "namespace": ns},
                "data": secret["data"],
            },
        )


def claim(ns, role, template):
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": f"state-{RELEASE}-{role}-0",
            "namespace": ns,
            "labels": template["metadata"].get("labels", {}),
        },
        "spec": template["spec"],
    }


def restore(source, ns, folder):
    talos.target()
    manifest = json.loads((folder / "manifest.json").read_text())
    talos.require(
        manifest["namespace"] == source and ns != source,
        "Restore must target a new namespace",
    )
    for role in CLAIMS:
        entry = manifest["claims"][role]
        talos.require(
            sha256(folder / f"{role}.tar") == entry["sha256"],
            f"Archive mismatch for {role}",
        )
    started = time.monotonic()
    namespace(ns, source)
    values = subprocess.run(
        [
            "helm",
            "--kube-context",
            talos.CONTEXT,
            "-n",
            source,
            "get",
            "values",
            RELEASE,
            "-o",
            "json",
        ],
        stdout=subprocess.PIPE,
        check=True,
        text=True,
    ).stdout
    values = json.loads(values)
    values["siteManagerMqttIPv4"] = []

    def fill(role):
        sts = statefulset(source, role)
        kube(
            "create",
            "-f",
            "-",
            obj=claim(ns, role, sts["spec"]["volumeClaimTemplates"][0]),
        )
        spec = sts["spec"]["template"]["spec"]

        def write(pod):
            with open(folder / f"{role}.tar", "rb") as f:
                exec_in(ns, pod, *TAR, "-xpf", "-", stdin=f, stdout=subprocess.DEVNULL)
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                again = Path(tmp) / "readback.tar"
                pull(ns, pod, again)
                talos.require(
                    listing(again) == manifest["claims"][role]["listing"],
                    f"Restored {role} differs",
                )

        run_helper(
            ns, role, spec["containers"][0]["image"], spec["affinity"], True, write
        )
        print("restored", role, flush=True)

    with ThreadPoolExecutor(len(CLAIMS)) as pool:
        list(pool.map(fill, CLAIMS))
    values_file = folder / "restore-values.json"
    values_file.write_text(json.dumps(values))
    try:
        subprocess.run(
            [
                "helm",
                "--kube-context",
                talos.CONTEXT,
                "-n",
                ns,
                "install",
                RELEASE,
                str(CHART),
                "-f",
                str(values_file),
                "--wait",
                "--timeout",
                "20m",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    finally:
        values_file.unlink()
    restored = identity(ns)
    seconds = round(time.monotonic() - started)
    talos.require(
        hashlib.sha256(json.dumps(restored["identity"]).encode()).hexdigest()
        == manifest["identity_sha256"]
        and {k: restored[k] for k in ("sites", "devices", "admins")}
        == manifest["counts"],
        "Restored identity or counts differ from the checkpoint",
    )
    print(
        f"PASS restored {manifest['started']} into {ns} in {seconds} s with matching identity and counts",
        flush=True,
    )


def discard(ns):
    """Delete a restored namespace and the volumes its claims retained."""
    talos.target()
    talos.require(ns != talos.NS, "Refusing to discard the source namespace")
    found = json.loads(
        kube("get", "namespace", "--ignore-not-found", "-o", "json", ns) or "{}"
    )
    if found:
        labels = found["metadata"].get("labels", {})
        talos.require(
            "uos.example.org/restore-of" in labels, "Not a restored namespace"
        )
        kube("delete", "namespace", ns, "--wait=true", "--timeout=300s", timeout=320)
    volumes = [
        pv["metadata"]["name"]
        for pv in talos.get("pv")["items"]
        if (pv["spec"].get("claimRef") or {}).get("namespace") == ns
    ]
    for name in volumes:
        kube("delete", "pv", name, "--wait=true", "--timeout=120s", timeout=140)
        kube(
            "-n",
            "longhorn-system",
            "delete",
            "volumes.longhorn.io",
            name,
            "--ignore-not-found",
            "--wait=true",
            "--timeout=300s",
            timeout=320,
        )
    print("discarded", ns, "and", len(volumes), "retained volumes", flush=True)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("checkpoint")
    c.add_argument("--namespace", default=talos.NS)
    c.add_argument(
        "--out", type=Path, required=True, help="New private directory outside Git"
    )
    r = sub.add_parser("restore")
    r.add_argument("--source", default=talos.NS)
    r.add_argument("--namespace", required=True)
    r.add_argument("--archive", type=Path, required=True)
    d = sub.add_parser("discard")
    d.add_argument("--namespace", required=True)
    args = parser.parse_args()
    if args.command == "checkpoint":
        talos.require(
            not args.out.resolve().is_relative_to(talos.ROOT),
            "Keep checkpoints outside the repository",
        )
        checkpoint(args.namespace, args.out)
    elif args.command == "restore":
        restore(args.source, args.namespace, args.archive)
    else:
        discard(args.namespace)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
