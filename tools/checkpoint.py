"""Take a consistent offline checkpoint of the split console, or restore one.

checkpoint: stop the seven roles in dependency order, copy each of the six
claims as a numeric-owner tar archive to a local directory, then start the
roles again and compare console identities. With Network 11 its own database
is an eighth role and a seventh claim. The archives hold database passwords,
private keys and console identity. Keep them out of Git.

upload and download: keep an off-site copy in Azure Blob Storage with the
operator's own Entra login. Each file becomes one blob tagged with its SHA-256,
the manifest last, so a listed manifest means a complete copy. The role should
create and read blobs but not delete them.

restore: create an isolated namespace with default-deny, copy the release's
two Secrets, write the archives into new claims and install the same chart.
The restored console has no route to Site Manager, devices or the tunnel.

rewind (used by tools/network11.py rollback): stop the console and write a
checkpoint of the same namespace back over its own claims. Everything changed
since that checkpoint is lost.
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import shlex
import shutil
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
# Network 11's own PostgreSQL, present only with chart mode network11.
NETDB = "netdb"
# Stop consumers before what they depend on. Start in reverse.
STOP = (("network",), ("core", "identity"), ("tunnel",), ("rabbit",), ("db", "mongo"))
SECRETS = ("uos-auth", "uos-pull")
COPIES = 2
CHART = talos.ROOT / "lab"
# Off-site copies. Override both for another subscription.
ACCOUNT = os.environ.get("UOS_BACKUP_ACCOUNT", "stexampleuosbackup")
CONTAINER = os.environ.get("UOS_BACKUP_CONTAINER", "uos-checkpoints")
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


def vendor(ns):
    """The pinned vendor image and node affinity that every role shares.

    Core always runs the vendor image; db may run upstream PostgreSQL.
    """
    spec = statefulset(ns, "core")["spec"]["template"]["spec"]
    image = spec["containers"][0]["image"]
    talos.require(
        image.startswith(talos_check.REPO + "@sha256:"),
        "Unexpected image",
    )
    return image, spec["affinity"]


def network11(ns):
    return bool(
        kube(
            "-n", ns, "get", "statefulset", f"{RELEASE}-{NETDB}",
            "--ignore-not-found", "-o", "name",
        ).strip()
    )


def claims(ns):
    return CLAIMS + ((NETDB,) if network11(ns) else ())


def order(ns):
    """Stop groups for this console. Network 11's database stops with the others."""
    if not network11(ns):
        return STOP
    return STOP[:-1] + (STOP[-1] + (NETDB,),)


def archived(manifest):
    roles = tuple(manifest["claims"])
    talos.require(
        set(CLAIMS) <= set(roles) <= set(CLAIMS) | {NETDB}, "Unexpected claims in manifest"
    )
    return roles


def scale(ns, role, replicas):
    kube("-n", ns, "scale", f"statefulset/{RELEASE}-{role}", f"--replicas={replicas}")


def stop(ns):
    for group in order(ns):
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


def generations(ns):
    """Changes when anything edits a role's StatefulSet, such as a Helm upgrade."""
    return {
        role: (sts["metadata"]["generation"], sts["spec"]["replicas"])
        for role in (r for group in order(ns) for r in group)
        for sts in (statefulset(ns, role),)
    }


def start(ns):
    for group in reversed(order(ns)):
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
                        {"name": "state", "mountPath": "/state", "readOnly": not write},
                        {"name": "spool", "mountPath": "/spool"},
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
                },
                # Node-local scratch for the archive, removed with the pod.
                {"name": "spool", "emptyDir": {"sizeLimit": "4Gi"}},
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


# Long exec streams through the API server drop every minute or two on this
# cluster (kubelet resets, a control-plane member across the WAN). Spool the
# archive inside the helper, then fetch it in short, separately retried reads.
SPOOL = "/spool/state.tar"
CHUNK = 8 << 20


def retry(pod, what, attempts, action):
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as error:
            if attempt == attempts:
                raise RuntimeError(f"Copy from {pod} failed: {error}") from error
            print("retrying", what, "from", pod, "after", type(error).__name__, flush=True)
            time.sleep(5)


def spool(ns, pod, attempts):
    """Archive the claim inside the helper once; return its size and SHA-256.

    A retry after a dropped stream may overlap a tar still running, so each
    run writes its own temporary file and renames it into place. The roles
    are stopped, so every run produces the same archive.
    """
    script = (
        f"test -s {SPOOL} || {{ part=$(mktemp -p /spool); "
        + shlex.join([*TAR, "-cpf"])
        + ' "$part" . && mv "$part" '
        + f"{SPOOL}; }}; wc -c < {SPOOL}; sha256sum {SPOOL}"
    )

    def run():
        out = exec_in(ns, pod, "sh", "-c", script, timeout=900).stdout.decode().split()
        if len(out) < 2 or not out[0].isdigit() or len(out[1]) != 64:
            raise ValueError(f"unexpected spool output {out!r}")
        return int(out[0]), out[1]

    return retry(pod, "archive", attempts, run)


def pull(ns, pod, path, attempts=5):
    """Copy a claim through the helper's spool and return its listing.

    Each read is checked for length, and the whole copy must match the
    spooled archive's size and SHA-256 before its listing is trusted.
    """
    size, digest = spool(ns, pod, attempts)
    with open(path, "wb") as f:
        for offset in range(0, size, CHUNK):
            want = min(CHUNK, size - offset)

            def read():
                data = exec_in(
                    ns, pod, "dd", f"if={SPOOL}", f"bs={CHUNK}", f"skip={offset // CHUNK}",
                    "count=1", "iflag=fullblock", "status=none", timeout=120,
                ).stdout
                if len(data) != want:
                    raise ValueError(f"read {len(data)} of {want} bytes at {offset}")
                return data

            f.write(retry(pod, f"bytes {offset}", attempts, read))
    if path.stat().st_size != size or sha256(path) != digest:
        raise RuntimeError(f"Copy from {pod} does not match its archive")
    return listing(path)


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


# Network 11 keeps its configuration in PostgreSQL and leaves MongoDB as the
# pre-migration copy.
NETDB_COUNTS = (
    "runuser -u postgres -- psql -XAt -d unifi-network -c "
    "'select (select count(*) from config.site), (select count(*) from config.device), "
    "(select count(*) from config.admin)' | tr '|' ' '"
)


def counts(ns):
    if network11(ns):
        out = executor(ns)(NETDB, NETDB_COUNTS).split()
    else:
        out = executor(ns)(
            "tunnel",
            'mongo 127.0.0.1:27117/ace --quiet --eval \'print(db.site.count() + " " + db.device.count() + " " + db.admin.count())\'',
        ).split()
    talos.require(len(out) == 3 and all(x.isdigit() for x in out), "Unexpected counts")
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
    if talos.IN_CLUSTER:
        # No Helm and no Secret access in the scheduled job, and the chart
        # sets no helm.sh/chart label: record the Helm owner only.
        meta = statefulset(ns, "db")["metadata"]
        talos.require(
            meta["labels"].get("app.kubernetes.io/managed-by") == "Helm"
            and meta.get("annotations", {}).get("meta.helm.sh/release-name") == RELEASE,
            "Console is not this Helm release",
        )
        return {"revision": None, "chart": meta["labels"].get("helm.sh/chart")}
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
    image, affinity = vendor(ns)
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
        held = generations(ns)
        talos.require(
            all(replicas == 0 for _, replicas in held.values()), "A role is not stopped"
        )

        def copy(role):
            path = out / f"{role}.tar"
            entries = run_helper(
                ns, role, image, affinity, False, lambda pod: pull(ns, pod, path)
            )
            entry = {
                "listing": entries,
                "bytes": path.stat().st_size,
                "sha256": sha256(path),
            }
            print("copied", role, entry["bytes"], "bytes", flush=True)
            return entry

        # Six parallel exec streams dropped repeatedly on 2026-12-20. Two did not.
        roles = claims(ns)
        with ThreadPoolExecutor(COPIES) as pool:
            manifest["claims"] = dict(zip(roles, pool.map(copy, roles)))
        talos.require(
            generations(ns) == held,
            "The release changed while its claims were copied. Discard this checkpoint.",
        )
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
    roles = archived(manifest)
    verify_archives(folder, manifest)
    started = time.monotonic()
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
    talos.require(
        (NETDB in roles) == bool((values.get("network11") or {}).get("enabled")),
        "The source's current values do not match the archive's Network version",
    )
    image, affinity = vendor(source)
    namespace(ns, source)

    def fill(role):
        sts = statefulset(source, role)
        kube(
            "create",
            "-f",
            "-",
            obj=claim(ns, role, sts["spec"]["volumeClaimTemplates"][0]),
        )

        def write(pod):
            with open(folder / f"{role}.tar", "rb") as f:
                exec_in(ns, pod, *TAR, "-xpf", "-", stdin=f, stdout=subprocess.DEVNULL)
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                again = Path(tmp) / "readback.tar"
                talos.require(
                    pull(ns, pod, again) == manifest["claims"][role]["listing"],
                    f"Restored {role} differs",
                )

        run_helper(ns, role, image, affinity, True, write)
        print("restored", role, flush=True)

    with ThreadPoolExecutor(len(roles)) as pool:
        list(pool.map(fill, roles))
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
        same_as(manifest, restored),
        "Restored identity or counts differ from the checkpoint",
    )
    print(
        f"PASS restored {manifest['started']} into {ns} in {seconds} s with matching identity and counts",
        flush=True,
    )


def verify_archives(folder, manifest):
    for role in archived(manifest):
        talos.require(
            sha256(folder / f"{role}.tar") == manifest["claims"][role]["sha256"],
            f"Archive mismatch for {role}",
        )


def same_as(manifest, now):
    return (
        hashlib.sha256(json.dumps(now["identity"]).encode()).hexdigest()
        == manifest["identity_sha256"]
        and {k: now[k] for k in ("sites", "devices", "admins")} == manifest["counts"]
    )


# Empties a claim before its archive is written back. The root keeps the
# setgid bit from the pod's fsGroup, and directories extracted under it would
# inherit that bit. Clear it as on a new claim (GNU chmod keeps a directory's
# setgid under a numeric mode); the archive's own "." entry restores the
# root's owner and mode last.
EMPTY = "find /state -mindepth 1 -maxdepth 1 -exec rm -rf -- {} + && chmod g-s /state"


def rewind(ns, folder):
    """Write a checkpoint of this namespace back over its own claims.

    Stops every role first, including Network 11's database. The caller
    sets the chart values that match the checkpoint and starts the roles.
    Claims the checkpoint does not hold are left untouched.
    """
    talos.target()
    manifest = json.loads((folder / "manifest.json").read_text())
    talos.require(manifest["namespace"] == ns, "Checkpoint is of another namespace")
    roles = archived(manifest)
    verify_archives(folder, manifest)
    image, affinity = vendor(ns)
    stop(ns)

    def put(role):
        def write(pod):
            exec_in(ns, pod, "sh", "-c", EMPTY, stdout=subprocess.DEVNULL)
            with open(folder / f"{role}.tar", "rb") as f:
                exec_in(ns, pod, *TAR, "-xpf", "-", stdin=f, stdout=subprocess.DEVNULL)
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                again = Path(tmp) / "readback.tar"
                talos.require(
                    pull(ns, pod, again) == manifest["claims"][role]["listing"],
                    f"Rewound {role} differs",
                )

        run_helper(ns, role, image, affinity, True, write)
        print("rewound", role, flush=True)

    with ThreadPoolExecutor(COPIES) as pool:
        list(pool.map(put, roles))
    return manifest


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


def az(*args, timeout=3600):
    command = [shutil.which("az") or "az", "storage", "blob", *args]
    command += ["--auth-mode", "login", "--account-name", ACCOUNT]
    command += ["--container-name", CONTAINER, "--only-show-errors", "-o", "json"]
    return subprocess.run(
        command, check=True, stdout=subprocess.PIPE, text=True, timeout=timeout
    ).stdout


def expected(folder):
    """Name to (bytes, sha256) for every file the manifest vouches for."""
    manifest = json.loads((folder / "manifest.json").read_text())
    files = {
        f"{role}.tar": (manifest["claims"][role]["bytes"], manifest["claims"][role]["sha256"])
        for role in archived(manifest)
    }
    path = folder / "manifest.json"
    files["manifest.json"] = (path.stat().st_size, sha256(path))
    return files


def remote(prefix):
    blobs = json.loads(az("list", "--prefix", prefix + "/", "--include", "m"))
    return {
        b["name"].split("/", 1)[1]: (
            b["properties"]["contentLength"],
            (b.get("metadata") or {}).get("sha256"),
        )
        for b in blobs
    }


def upload(folder):
    folder = folder.resolve()
    files = expected(folder)
    for name, (size, digest) in files.items():
        path = folder / name
        talos.require(
            path.stat().st_size == size and sha256(path) == digest,
            f"{name} no longer matches its manifest",
        )
    existing = remote(folder.name)

    def put(name):
        if name in existing:
            talos.require(existing[name] == files[name], f"{name} differs off-site")
            return
        az(
            "upload",
            "--name", f"{folder.name}/{name}",
            "--file", str(folder / name),
            "--metadata", f"sha256={files[name][1]}",
            "--overwrite", "false",
            "--max-connections", "4",
            "--no-progress",
        )
        print("uploaded", name, files[name][0], "bytes", flush=True)

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(put, [n for n in files if n != "manifest.json"]))
    put("manifest.json")
    talos.require(remote(folder.name) == files, "Off-site copy does not match")
    print("PASS uploaded", folder.name, "to", f"{ACCOUNT}/{CONTAINER}", flush=True)


def download(name, out):
    out.mkdir(parents=True, exist_ok=False)
    blobs = remote(name)
    talos.require("manifest.json" in blobs, "No complete off-site copy by that name")
    for file, (size, digest) in blobs.items():
        path = out / file
        az("download", "--name", f"{name}/{file}", "--file", str(path), "--max-connections", "4", "--no-progress")
        talos.require(
            path.stat().st_size == size and sha256(path) == digest,
            f"{file} does not match its recorded hash",
        )
        print("downloaded", file, size, "bytes", flush=True)
    talos.require(expected(out) == blobs, "Download does not match its manifest")
    print("PASS downloaded", name, "to", out, flush=True)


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
    u = sub.add_parser("upload")
    u.add_argument("--archive", type=Path, required=True)
    g = sub.add_parser("download")
    g.add_argument("--name", required=True, help="Checkpoint folder name, such as 20261220T042422Z")
    g.add_argument("--out", type=Path, required=True, help="New private directory outside Git")
    args = parser.parse_args()
    if args.command == "checkpoint":
        talos.require(
            not args.out.resolve().is_relative_to(talos.ROOT),
            "Keep checkpoints outside the repository",
        )
        checkpoint(args.namespace, args.out)
    elif args.command == "restore":
        restore(args.source, args.namespace, args.archive)
    elif args.command == "upload":
        upload(args.archive)
    elif args.command == "download":
        talos.require(
            not args.out.resolve().is_relative_to(talos.ROOT),
            "Keep checkpoints outside the repository",
        )
        download(args.name, args.out)
    else:
        discard(args.namespace)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
