"""Take a checkpoint of the split console, offline or online, or restore one.

checkpoint: stop the seven roles in dependency order, copy each of the six
claims as a numeric-owner tar archive to a local directory, then start the
roles again and compare console identities. With Network 11 its own database
is an eighth role and a seventh claim. The archives hold database passwords,
private keys and console identity. Keep them out of Git.

online: copy a running console without stopping it. Needs Network 11 on its own
PostgreSQL. pg_basebackup copies both database clusters at the same time, then
the other roles' files follow. Logs, broker queues and the stale MongoDB and
vendor PostgreSQL copies are left out, so it cannot be used for a rewind.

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
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import current_thread, main_thread
from typing import NamedTuple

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
COUNTED = ("sites", "devices", "admins")
COPIES = 2
CHART = talos.ROOT / "lab"
# What an online checkpoint copies: role -> (container, mount, path in the
# claim, content to leave out). Every role recreates what is left out.
FILES = {
    "core": (
        ("core", "/data", "core", ("unifi-core/logs",)),
        ("core", "/persistent", "persistent", ()),
        ("core", "/srv", "srv", ()),
    ),
    "identity": (
        ("identity", "/data", "identity", ("ulp-go/log", "ulp-go/tmp")),
        ("directory", "/data/unifi-directory", "directory", ("log", "tmp")),
    ),
    "network": (("network", "/data", "network", ("unifi/logs", "unifi/run")),),
    # A new broker database on the retained cookie and certificates.
    "rabbit": (("rabbit", "/var/lib/rabbitmq", "rabbit", ("mnesia",)),),
}
DATABASES = ("db", NETDB)
# Not read since Network 11 migrated. The offline checkpoint keeps it.
OMITTED = "mongo"
# Entries of a claim's filesystem, not of the console. Not in an online copy.
ROOT_ENTRIES = (".", "lost+found")
# Off-site copies. Override both for another subscription.
ACCOUNT = os.environ.get("UOS_BACKUP_ACCOUNT", "stexampleuosbackup")
CONTAINER = os.environ.get("UOS_BACKUP_CONTAINER", "uos-checkpoints")
# Picks one of several signed-in Azure accounts without changing the default.
SUBSCRIPTION = os.environ.get("UOS_BACKUP_SUBSCRIPTION", "")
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


def online(manifest):
    return manifest.get("kind") == "online"


def archived(manifest):
    roles = tuple(manifest["claims"])
    if online(manifest):
        talos.require(
            set(roles) == {*FILES, *DATABASES}, "Unexpected claims in online manifest"
        )
        return roles
    talos.require(
        set(CLAIMS) <= set(roles) <= set(CLAIMS) | {NETDB}, "Unexpected claims in manifest"
    )
    return roles


def scale(ns, role, replicas, *conditions):
    kube(
        "-n", ns, "scale", f"statefulset/{RELEASE}-{role}", f"--replicas={replicas}",
        *conditions,
    )


def stop(ns):
    for group in order(ns):
        for role in group:
            scale(ns, role, 0)
        wait_stopped(ns, group)


def wait_stopped(ns, group):
    for role in group:
        kube(
            "-n", ns, "wait", "--for=delete", f"pod/{RELEASE}-{role}-0",
            "--timeout=300s", timeout=320,
        )
    print("stopped", ",".join(group), flush=True)


class RoleState(NamedTuple):
    uid: str
    generation: int
    replicas: int


def role_state(sts):
    meta = sts["metadata"]
    return RoleState(meta["uid"], meta["generation"], sts["spec"]["replicas"])


def generations(ns, groups=None):
    """Changes when a role's StatefulSet is edited or replaced."""
    return {
        role: role_state(statefulset(ns, role))
        for group in groups or order(ns) for role in group
    }


def rollout(ns, role):
    kube(
        "-n", ns, "rollout", "status", f"statefulset/{RELEASE}-{role}",
        "--timeout=900s", timeout=920,
    )


def start(ns):
    for group in reversed(order(ns)):
        for role in group:
            scale(ns, role, 1)
        for role in group:
            rollout(ns, role)
        print("started", ",".join(group), flush=True)


def check_role(ns, role, expected, when):
    sts = statefulset(ns, role)
    meta = sts["metadata"]
    talos.require(
        role_state(sts) == expected and not meta.get("deletionTimestamp"),
        f"{role} changed {when}",
    )
    return meta["resourceVersion"]


def checked_scale(ns, role, expected, replicas):
    # Status updates change resourceVersion during shutdown. Pin the fresh read
    # for this write only, and never adopt another writer's spec or a replacement.
    version = check_role(ns, role, expected, f"before scaling to {replicas}")
    scale(
        ns, role, replicas, f"--current-replicas={expected.replicas}",
        f"--resource-version={version}",
    )
    # A change to spec.replicas advances the StatefulSet generation once.
    return RoleState(expected.uid, expected.generation + 1, replicas)


def failure_message(error):
    lines = [str(error), *getattr(error, "__notes__", ())]
    return "\n".join(lines).strip() or type(error).__name__


class CheckpointInterrupts:
    """Defer Ctrl-C by default, from before the first scale through the last restart."""

    def __enter__(self):
        self.pending = None
        self.immediate = False
        self.previous = signal.getsignal(signal.SIGINT) if current_thread() is main_thread() else None
        if callable(self.previous):
            signal.signal(signal.SIGINT, self.receive)
        return self

    def receive(self, signum, frame):
        self.pending = (signum, frame)
        # Don't replace an exception already unwinding a wait or copy.
        if self.immediate and sys.exception() is None:
            self.immediate = False
            self.check()
            self.immediate = True

    def check(self):
        if self.pending is not None:
            pending, self.pending = self.pending, None
            self.previous(*pending)

    def interruptible(self, action, *args):
        try:
            self.immediate = True
            self.check()
            return action(*args)
        finally:
            self.immediate = False

    def __exit__(self, kind, failure, traceback):
        if not callable(self.previous):
            return
        signal.signal(signal.SIGINT, self.previous)
        try:
            self.check()
        except BaseException as interrupt:
            note = "SIGINT deferred until checkpoint recovery finished"
            if failure is None:
                interrupt.add_note(note)
                raise
            failure.add_note(f"{note}: {failure_message(interrupt)}")


def resume(ns, groups, held, changed):
    """Finish peers together, then confirm all prerequisites before continuing."""
    failures = []
    output_error = None
    prerequisites = []
    pending = changed.copy()
    remaining = reversed(groups)
    for group in remaining:
        if not pending:
            break
        started = []
        for role in group:
            # Record even unowned prerequisites as we consume each group once.
            prerequisites.append(role)
            if role not in pending:
                continue
            replicas = pending.pop(role)
            try:
                held[role] = checked_scale(ns, role, held[role], replicas)
                started.append(role)
            except BaseException as error:
                failures.append((f"restart {role} (replicas={replicas})", error))
        for role in started:
            try:
                rollout(ns, role)
            except BaseException as error:
                failures.append((f"rollout {role}", error))
                continue
            if output_error is None:
                try:
                    print("started", role, flush=True)
                except BaseException as error:
                    # Losing the progress stream does not make a rollout unsafe.
                    output_error = error
        # A prerequisite can change during a later rollout.
        if not failures:
            for role in prerequisites:
                try:
                    check_role(ns, role, held[role], "during restart")
                except BaseException as error:
                    failures.append((f"verify {role}", error))
        if failures:
            break
    if output_error is not None:
        if not failures:
            raise output_error
        failures.append(("report progress", output_error))
    if failures:
        report = "Checkpoint recovery failed: " + "; ".join(
            f"{step}: {failure_message(error)}" for step, error in failures
        )
        if pending:
            blocked = (f"{r}={pending[r]}" for group in remaining for r in group if r in pending)
            report += "; restarts blocked: " + ", ".join(blocked)
        for _, error in failures:
            if not isinstance(error, Exception):
                error.add_note(report)
                raise error
        raise RuntimeError(report)


@contextmanager
def offline(ns):
    groups = order(ns)
    held = generations(ns, groups)
    roles = claims(ns)
    talos.require(set(held) == {*roles, "tunnel"}, "Role layout changed before shutdown")
    changed = {}

    def stop_role(role):
        previous = held[role]
        if not previous.replicas:
            return
        try:
            held[role] = checked_scale(ns, role, previous, 0)
            changed[role] = previous.replicas
        except BaseException as error:
            # A lost response and another writer's stop are indistinguishable.
            error.add_note(f"Stop unconfirmed for {role}. Check replica count (was {previous.replicas}).")
            raise

    with CheckpointInterrupts() as interrupts:
        try:
            for group in groups:
                for role in group:
                    # Never split an acknowledged scale from its ownership record.
                    interrupts.check()
                    stop_role(role)
                interrupts.interruptible(wait_stopped, ns, group)
            stopped = interrupts.interruptible(generations, ns)
            talos.require(all(s.replicas == 0 for s in stopped.values()), "A role is not stopped")
            talos.require(stopped == held, "A role changed during shutdown")
            yield roles, interrupts
            talos.require(
                interrupts.interruptible(generations, ns) == held,
                "The release changed while its claims were copied. Discard this checkpoint.",
            )
        except BaseException as failure:
            try:
                resume(ns, groups, held, changed)
            except BaseException as recovery:
                failure.add_note(failure_message(recovery))
            raise
        else:
            resume(ns, groups, held, changed)
    talos.require(generations(ns) == held, "A role changed during restart")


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


def exec_in(ns, pod, *cmd, stdin=None, stdout=subprocess.PIPE, timeout=900, container=None):
    flags = [*(["-i"] if stdin else []), *(["-c", container] if container else [])]
    return subprocess.run(
        [*talos.K, "-n", ns, "exec", *flags, pod, "--", *cmd],
        stdin=stdin,
        stdout=stdout,
        check=True,
        timeout=timeout,
    )


def listing(path, skip=()):
    """Digest of every archived entry: name, type, mode, owner, file mtime, link and content.

    Directory mtimes are left out. They change whenever an entry is added.
    """
    entries = []
    with tarfile.open(path, "r:") as archive:
        for m in archive:
            name = m.name.removeprefix("./").rstrip("/")
            if name in skip:
                continue
            content = ""
            if m.isfile():
                digest = hashlib.sha256()
                with archive.extractfile(m) as f:
                    for block in iter(lambda: f.read(1 << 20), b""):
                        digest.update(block)
                content = digest.hexdigest()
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
        return measured(exec_in(ns, pod, "sh", "-c", script, timeout=900).stdout)

    return retry(pod, "archive", attempts, run)


def measured(output):
    """Size and SHA-256 from the end of a spool script's output."""
    out = output.decode().split()[-3:]
    if len(out) < 3 or not out[0].isdigit() or len(out[1]) != 64:
        raise ValueError(f"unexpected spool output {out!r}")
    return int(out[0]), out[1]


def pull(ns, pod, path, attempts=5, skip=()):
    """Copy a claim through the helper's spool and return its listing."""
    size, digest = spool(ns, pod, attempts)
    fetch(ns, pod, SPOOL, size, digest, path, attempts)
    return listing(path, skip)


def fetch(ns, pod, source, size, digest, path, attempts=5, **where):
    """Copy a spooled archive out of a pod.

    Each read is checked for length, and the whole copy must match the
    spooled archive's size and SHA-256.
    """
    with open(path, "wb") as f:
        for offset in range(0, size, CHUNK):
            want = min(CHUNK, size - offset)

            def read():
                data = exec_in(
                    ns, pod, "dd", f"if={source}", f"bs={CHUNK}", f"skip={offset // CHUNK}",
                    "count=1", "iflag=fullblock", "status=none", timeout=120, **where,
                ).stdout
                if len(data) != want:
                    raise ValueError(f"read {len(data)} of {want} bytes at {offset}")
                return data

            f.write(retry(pod, f"bytes {offset}", attempts, read))
    if path.stat().st_size != size or sha256(path) != digest:
        raise RuntimeError(f"Copy from {pod} does not match its archive")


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
    talos.require(int(out[0]) > 0, "Network has no site")
    return dict(zip(COUNTED, map(int, out)))


def identity(ns, configured=True, attempts=6):
    """Private fingerprints of Core, Network, broker root and PostgreSQL cluster, plus counts.

    Retries while a just-started console settles.
    """
    for attempt in range(attempts):
        try:
            core, network, broker, pg = snapshot(
                executor(ns), configured=configured, legacy=not network11(ns)
            )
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
    with offline(ns) as (roles, interrupts):
        stopped = time.monotonic()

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
        pool = ThreadPoolExecutor(COPIES)
        try:
            copies = {}
            for role in roles:
                # Don't interrupt submit between starting a worker and registering it for shutdown.
                interrupts.check()
                copies[role] = pool.submit(copy, role)
            for role, future in copies.items():
                manifest["claims"][role] = interrupts.interruptible(future.result)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        copied = time.monotonic()
    after = identity(ns)
    manifest.update(
        finished=now().isoformat(),
        offline_seconds=round(time.monotonic() - t0),
        copy_seconds=round(copied - stopped),
        counts={k: before[k] for k in COUNTED},
        identity_sha256=hashlib.sha256(
            json.dumps(before["identity"]).encode()
        ).hexdigest(),
        listing_format="tar-entries-v3",
    )
    talos.require(
        before == after, "Console identity or counts changed across the checkpoint"
    )
    pending = out / "manifest.json.tmp"
    try:
        pending.write_text(json.dumps(manifest, indent=2) + "\n")
        pending.replace(out / "manifest.json")
    except BaseException as failure:
        try:
            pending.unlink(missing_ok=True)
        except OSError as cleanup:
            failure.add_note(f"Could not remove the temporary manifest: {cleanup}")
        raise
    print(
        "PASS checkpoint", out, "offline", manifest["offline_seconds"], "s", flush=True
    )


# Scratch space in each live container, removed when the checkpoint ends.
LIVE = "/tmp/uos-online-"


def renamed(prefix):
    """Tar options that store "." as this path of the claim."""
    return [*TAR[3:], "--one-file-system", f"--transform=s,^\\.,{prefix},S"]


# GNU tar exits 1 when a file changed while it was read. Try again, and fail
# if it never holds still.
STEADY = """
steady() {
    for try in 1 2 3; do
        cp "$stage/out" "$stage/part"
        rc=0; tar -rf "$stage/part" "$@" || rc=$?
        if [ "$rc" = 0 ]; then mv "$stage/part" "$stage/out"; return 0; fi
        [ "$rc" = 1 ] || return "$rc"
        sleep 2
    done
    echo "Files kept changing" >&2; return 1
}
"""


def files_script(stage, sources):
    """Archive a live container's files, named as in its claim."""
    lines = [f"set -eu; umask 077; stage={stage}; mkdir $stage; tar -cf $stage/out -T /dev/null", STEADY]
    for _, mount, prefix, leave in sources:
        # Keep the directories themselves, with their owners and modes.
        excludes = [f"--exclude=./{path}/*" for path in leave]
        lines.append(
            "steady "
            + shlex.join([*renamed(prefix), "--anchored", "--wildcards", *excludes, "-C", mount, "."])
        )
    lines.append('wc -c < "$stage/out"; sha256sum "$stage/out"')
    return "\n".join(lines)


def database_script(stage):
    """Copy a running PostgreSQL cluster, verify it, and archive it as its claim."""
    return "\n".join(
        (
            f"set -eu; stage={stage}; bin=/usr/lib/postgresql/$PG_MAJOR/bin",
            "test -d /pg/$PG_MAJOR; mkdir -m 0711 $stage",
            "install -d -m 0700 -o postgres -g postgres $stage/base; cd $stage",
            "runuser -u postgres -- $bin/pg_basebackup -h /run/postgresql -w -c fast -X stream"
            " -l uos-online -D $stage/base/$PG_MAJOR >&2",
            "runuser -u postgres -- $bin/pg_verifybackup -q $stage/base/$PG_MAJOR >&2",
            "umask 077",
            "tar -cf out " + shlex.join([*renamed("postgres"), "--no-recursion", "-C", "/pg", "."]),
            "marks=$(cd /pg && ls -d ./initialized ./$PG_MAJOR.initialized 2>/dev/null || true); test -n \"$marks\"",
            "tar -rf out " + shlex.join([*renamed("postgres"), "-C", "/pg"]) + " $marks",
            "tar -rf out " + shlex.join(renamed("postgres")) + " -C $stage/base ./$PG_MAJOR",
            "rm -rf $stage/base; wc -c < $stage/out; sha256sum $stage/out",
        )
    )


def join(parts, path):
    """Concatenate tar archives into one."""
    with open(path, "wb") as out:
        for part in parts:
            with tarfile.open(part, "r:") as archive:
                archive.getmembers()
                end = archive.offset
            with open(part, "rb") as f:
                while end:
                    block = f.read(min(end, 1 << 20))
                    talos.require(block, "Archive ended early")
                    out.write(block)
                    end -= len(block)
            part.unlink()
        out.write(b"\0" * 1024)


def running(ns):
    """Changes when a role is edited, replaced or restarted."""
    pods = {}
    for role in (r for group in order(ns) for r in group):
        pod = talos.get("pod", "-n", ns, f"{RELEASE}-{role}-0")
        pods[role] = (
            pod["metadata"]["uid"],
            sorted((c["name"], c["restartCount"], c["ready"]) for c in pod["status"]["containerStatuses"]),
        )
        talos.require(all(c[2] for c in pods[role][1]), f"{role} is not ready")
    return pods, generations(ns)


def take_online(ns, out):
    talos.target()
    talos.require(network11(ns), "An online checkpoint needs Network 11 on its own PostgreSQL")
    image, _ = vendor(ns)
    held = running(ns)
    before = identity(ns)
    out.mkdir(parents=True, exist_ok=False)
    started, t0 = now(), time.monotonic()
    # One entry per container that is copied from.
    jobs = [(role, role, None) for role in DATABASES]
    for role, sources in FILES.items():
        for container in dict.fromkeys(s[0] for s in sources):
            jobs.append((role, container, [s for s in sources if s[0] == container]))

    def clean(job):
        role, container, _ = job
        exec_in(ns, f"{RELEASE}-{role}-0", "sh", "-c", f"rm -rf {LIVE}*", container=container, timeout=60)

    def capture(job):
        role, container, sources = job
        pod, tries = f"{RELEASE}-{role}-0", iter(range(1, 100))

        def run():
            # A dropped stream can leave the last attempt running, so each
            # attempt has its own directory.
            stage = f"{LIVE}{next(tries)}"
            script = files_script(stage, sources) if sources else database_script(stage)
            result = exec_in(ns, pod, "sh", "-c", script, container=container, timeout=600)
            return (f"{stage}/out", *measured(result.stdout))

        return retry(pod, f"{container} archive", 3, run)

    def collect(item):
        (role, container, _), (source, size, digest) = item
        path = out / f"{role}.{container}.part"
        fetch(ns, f"{RELEASE}-{role}-0", source, size, digest, path, container=container)
        return path

    try:
        with ThreadPoolExecutor(COPIES) as pool:
            list(pool.map(clean, jobs))
            # Databases together and first: files they refer to come after.
            spooled = list(pool.map(capture, jobs[: len(DATABASES)]))
            databases = time.monotonic() - t0
            spooled += pool.map(capture, jobs[len(DATABASES):])
            captured = time.monotonic() - t0
            print("captured in", round(captured), "s, databases in", round(databases), "s", flush=True)
            parts = list(pool.map(collect, zip(jobs, spooled)))
    finally:
        with ThreadPoolExecutor(COPIES) as pool:
            list(pool.map(clean, jobs))
    claimed = {}
    for role in dict.fromkeys(job[0] for job in jobs):
        path = out / f"{role}.tar"
        join([p for p, job in zip(parts, jobs) if job[0] == role], path)
        claimed[role] = {
            "listing": listing(path, ROOT_ENTRIES),
            "bytes": path.stat().st_size,
            "sha256": sha256(path),
        }
        print("copied", role, claimed[role]["bytes"], "bytes", flush=True)
    after = identity(ns)
    talos.require(running(ns) == held, "A role changed during the copy. Discard this checkpoint.")
    talos.require(before["identity"] == after["identity"], "Console identity changed during the copy")
    manifest = {
        "kind": "online",
        "namespace": ns,
        "release": RELEASE,
        "image": image,
        "helm": release(ns),
        "started": started.isoformat(),
        "finished": now().isoformat(),
        "offline_seconds": 0,
        "database_seconds": round(databases),
        "capture_seconds": round(captured),
        "claims": claimed,
        "left_out": {OMITTED: ["*"], "db": ["main", "migrate"]}
        | {
            role: [f"{prefix}/{path}" for _, _, prefix, leave in sources for path in leave]
            for role, sources in FILES.items()
        },
        "counts": {k: before[k] for k in COUNTED},
        # The owner may adopt a device meanwhile. Either count is right then.
        "counts_after": {k: after[k] for k in COUNTED},
        "identity_sha256": hashlib.sha256(json.dumps(before["identity"]).encode()).hexdigest(),
        "listing_format": "tar-entries-v3",
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print("PASS online checkpoint", out, "with the console running", flush=True)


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
    skip = ROOT_ENTRIES if online(manifest) else ()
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
                    pull(ns, pod, again, skip=skip) == manifest["claims"][role]["listing"],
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
        and {k: now[k] for k in COUNTED} in (manifest["counts"], manifest.get("counts_after"))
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
    talos.require(not online(manifest), "Rewind needs an offline checkpoint")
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
    command += ["--subscription", SUBSCRIPTION] if SUBSCRIPTION else []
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
    o = sub.add_parser("online")
    o.add_argument("--namespace", default=talos.NS)
    o.add_argument(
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
    if args.command in ("checkpoint", "online"):
        talos.require(
            not args.out.resolve().is_relative_to(talos.ROOT),
            "Keep checkpoints outside the repository",
        )
        (checkpoint if args.command == "checkpoint" else take_online)(args.namespace, args.out)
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
        sys.exit(failure_message(error))
