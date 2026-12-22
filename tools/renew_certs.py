"""Renew the split console's internal certificates without touching database passwords.

Issues both CA bundles and every peer and MongoDB leaf together in a
disposable pod with no network, keeps every database password from the
existing Secret, then stops and restarts every role. When External Secrets
owns the Secret, the new certificates go to its Key Vault document and the
tool waits for the cluster copy. Otherwise key material stays in memory and
in the cluster. Nothing private is printed.

    python tools/renew_certs.py --namespace uos-restore --days 730
"""

import argparse
import base64
import json
import subprocess
import sys
import time

if __package__:
    from . import checkpoint, talos, vault
else:
    import checkpoint
    import talos
    import vault

SECRET = "uos-auth"
PASSWORDS = ("core", "ulp")
OPTIONAL = ("directory", "network")  # chart modes directory and network11
CERTS = (
    "bridge.crt",
    "ca.crt",
    "client.pem",
    "core.pem",
    "identity.pem",
    "network.pem",
    "rabbit.pem",
    "server.pem",
    "tunnel.pem",
)
POD = "uos-renew-certs"
EXPIRY = r"""
for f in /peer/ca.crt /peer/identity.pem /tls/ca.crt /tls/identity.pem; do
    [ -f "$f" ] && openssl x509 -noout -enddate -in "$f" | cut -d= -f2
done
true
"""


def generator(ns, image, affinity):
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": POD, "namespace": ns},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "imagePullSecrets": [{"name": "uos-pull"}],
            "affinity": affinity,
            "containers": [
                {
                    "name": "issue",
                    "image": image,
                    "command": ["sleep", "600"],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        {"name": "tls", "mountPath": "/tls"},
                        {"name": "tmp", "mountPath": "/tmp"},
                        {"name": "lab", "mountPath": "/lab"},
                    ],
                }
            ],
            "volumes": [
                {"name": n, "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"}}
                for n in ("tls", "tmp", "lab")
            ],
        },
    }


def issue(ns, days):
    """Run the reviewed generators in renewal mode and return the new cert keys."""
    talos.kube(
        "create",
        "-f",
        "-",
        obj=generator(ns, *checkpoint.vendor(ns)),
    )
    try:
        talos.kube(
            "-n",
            ns,
            "wait",
            "--for=condition=Ready",
            f"pod/{POD}",
            "--timeout=300s",
            timeout=320,
        )
        scripts = {
            "certificates.sh": (talos.ROOT / "lab/certificates.sh").read_bytes(),
            "credentials.sh": (talos.ROOT / "lab/split/credentials.sh").read_bytes(),
        }
        for name, body in scripts.items():
            subprocess.run(
                [
                    *talos.K,
                    "-n",
                    ns,
                    "exec",
                    "-i",
                    POD,
                    "--",
                    "/bin/sh",
                    "-c",
                    f"cat > /lab/{name}",
                ],
                input=body,
                check=True,
                timeout=60,
            )
        out = subprocess.run(
            [
                *talos.K,
                "-n",
                ns,
                "exec",
                POD,
                "--",
                "env",
                "RENEW=1",
                f"CERT_DAYS={days}",
                "/bin/bash",
                "/lab/credentials.sh",
            ],
            stdout=subprocess.PIPE,
            check=True,
            timeout=300,
        ).stdout
        fresh = json.loads(out)["stringData"]
        del out
    finally:
        talos.kube(
            "-n", ns, "delete", "pod", POD, "--wait=true", "--timeout=120s", timeout=140
        )
    talos.require(set(fresh) == set(CERTS), "Unexpected renewal output")
    return {k: base64.b64encode(v.encode()).decode() for k, v in fresh.items()}


def expiry(ns):
    """Distinct notAfter dates of the certificates each running role has mounted."""
    run = checkpoint.executor(ns)
    return {
        role: sorted(set(run(role, EXPIRY).splitlines()))
        for role in ("core", "identity", "network", "rabbit", "tunnel", "mongo")
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--days", type=int, default=90, help="Leaf lifetime in days")
    args = parser.parse_args()
    talos.require(1 <= args.days <= 3650, "Choose 1-3650 days")
    ns = args.namespace
    talos.target()
    current = talos.get("secret", "-n", ns, SECRET)
    data = current["data"]
    talos.require(
        {*CERTS, *PASSWORDS} <= set(data) <= {*CERTS, *PASSWORDS, *OPTIONAL},
        "Unexpected Secret keys",
    )
    before = checkpoint.identity(ns)
    new = issue(ns, args.days)
    replacement = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": current["type"],
        "metadata": {
            "name": SECRET,
            "namespace": ns,
            "resourceVersion": current["metadata"]["resourceVersion"],
            **(
                {"labels": current["metadata"]["labels"]}
                if current["metadata"].get("labels")
                else {}
            ),
        },
        "data": {**data, **new},
    }
    talos.require(
        all(replacement["data"][k] == data[k] for k in set(data) - set(CERTS)),
        "Passwords changed",
    )
    started = time.monotonic()
    checkpoint.stop(ns)
    try:
        if vault.owner(current):
            vault.save(ns, current, new)
        else:
            talos.kube("replace", "-f", "-", obj=replacement)
    finally:
        checkpoint.start(ns)
    after = checkpoint.identity(ns)
    talos.require(before == after, "Console identity or counts changed across renewal")
    print(
        json.dumps(
            {
                "offline_seconds": round(time.monotonic() - started),
                "expiry": expiry(ns),
            },
            indent=1,
        )
    )
    print(
        "PASS renewed internal certificates with unchanged passwords and console identity"
    )


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
