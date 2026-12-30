"""Qualify a new, private Compose project using the manifest locked by uos.py."""

import json
import os
from pathlib import Path
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
PIN = json.loads((ROOT / "charts/uos/release.json").read_text())
IMAGE = "uosserver@" + PIN["manifest"]
PROJECT = "uos-direct-" + uuid.uuid4().hex[:12]
ENV = dict(os.environ, UOS_IMAGE=IMAGE, COMPOSE_DISABLE_ENV_FILE="1")
COMPOSE = ["docker", "compose", "-p", PROJECT, "-f", str(ROOT / "lab/compose.yaml")]


def run(args, *, capture=False, timeout=240):
    result = subprocess.run(
        args, env=ENV, capture_output=True, text=True, errors="replace", timeout=timeout
    )
    if result.returncode:
        # Service logs and diagnostics can include private console data.
        raise RuntimeError(f"{args[0]} operation failed ({result.returncode})")
    return result.stdout.strip() if capture else None


def compose(*args, **options):
    return run([*COMPOSE, *args], **options)


def shell(service, script):
    try:
        return compose(
            "exec", "-T", service, "/bin/bash", "-ec", script, capture=True, timeout=35
        )
    except RuntimeError as exc:
        raise RuntimeError(f"{service} verification failed") from exc


def snapshot(execute=shell, *, configured=False, legacy=True):
    # Pass legacy=False with Network 11. It keeps its data in PostgreSQL, and a
    # console restored from an online checkpoint has an empty MongoDB.
    # Check from Core's namespace too. A healthy container could be stranded
    # in the old loopback namespace following a Docker restart.
    if configured:
        # The Network probe separately verifies the protected proxy response.
        console = r"""
        curl -kfsS --max-time 3 https://127.0.0.1/api/system |
          jq -e '(.deviceState == "setup" or .deviceState == "updateAvailable") and .deviceErrorCode == null' >/dev/null
        curl -fsS --max-time 3 http://127.0.0.1:11081/api/system |
          jq -e '.isSetup == true' >/dev/null
        """
    else:
        console = r"""
        curl -kfsS --max-time 3 https://127.0.0.1/proxy/network/status |
          jq -e '.meta | .rc == "ok" and (.uuid | type == "string" and length > 0)' >/dev/null
        curl -kfsS --max-time 3 https://127.0.0.1/api/system |
          jq -e '.deviceState == "notSetup" and .isSetup == false and .deviceErrorCode == null' >/dev/null
        """
    core = execute(
        "core",
        r"""
        set -o pipefail
        bash /lab/ready.sh
        curl -fsS --max-time 3 http://127.0.0.1:9080/api/v2/info >/dev/null
        curl -fsS --max-time 3 http://127.0.0.1:8081/status |
          jq -e '.meta | .server_running and .db_connected and .ucore_installation' >/dev/null
        """
        + console
        + r"""
        curl -fsS --max-time 3 http://127.0.0.1:11081/api/system |
          jq -er '.hardware.uuid' | cmp - /data/uos_uuid
        sha256sum /data/uos_uuid
    """,
    )
    network = execute(
        "network",
        r"""
        set -o pipefail
        bash /lab/ready.sh
        curl -fsS --max-time 3 http://127.0.0.1:8081/status |
          jq -er '.meta.uuid | select(type=="string" and length>0)' | sha256sum
    """,
    )
    broker = execute(
        "rabbit",
        r"""
        set -o pipefail
        runuser -u rabbitmq -- env HOME=/var/lib/rabbitmq ERL_FLAGS='+S 2:2' \
          rabbitmqctl -q list_connections state | grep -q '^running$'
        sha256sum /etc/rabbitmq/ssl/root.cert
    """,
    )
    pg = execute(
        "db",
        r"""
        set -o pipefail
        for db in unifi-core ulp-go ulp-go-syslog; do
            runuser -u postgres -- psql -XAt -d "$db" -c "select count(*) from pg_tables where schemaname='public'"
        done
        runuser -u postgres -- psql -XAt -c "select system_identifier from pg_control_system()" | sha256sum
    """,
    ).splitlines()
    tables = [int(n) for n in pg[:3]]
    collections = int(
        execute(
            "tunnel",
            "mongo 127.0.0.1:27117/ace --quiet --eval 'db.getCollectionNames().length'",
        )
    )
    if min(tables) < 1 or legacy and collections < 1:
        raise RuntimeError("Missing database content")
    print(
        f"PASS Core, identity, Network, AMQP, PostgreSQL tables {tables}, ace collections {collections}",
        flush=True,
    )
    return core, network, broker, pg[3]


def verify_mongo(execute=shell):
    execute(
        "mongo",
        r"""
        bash /lab/mongo-ready.sh
        if mongo --ssl --sslCAFile /tls/ca.crt localhost:27117/ace --quiet --eval 'db.stats()' >/dev/null 2>&1; then exit 1; fi
        if mongo localhost:27117/ace --quiet --eval 'db.stats()' >/dev/null 2>&1; then exit 1; fi
    """,
    )
    print(
        "PASS Mongo accepted the lab certificate and rejected cleartext and missing client identity",
        flush=True,
    )


def qualify():
    compose("up", "-d", "--wait", "--wait-timeout", "180")
    container_ids = compose("ps", "-q", capture=True).splitlines()
    if len(container_ids) != 8:
        raise RuntimeError("Expected seven containers and one network sandbox")
    verify_mongo()
    for container_id in container_ids:
        run(
            [
                "docker",
                "exec",
                container_id,
                "/bin/bash",
                "-ec",
                "! grep -x systemd /proc/[0-9]*/comm 2>/dev/null",
            ]
        )
    first = snapshot()
    for _ in range(2):
        time.sleep(10)
        if snapshot() != first:
            raise RuntimeError("Unstable identity, broker CA or PostgreSQL cluster")
    return first


def guard_tests():
    run(
        [
            "docker",
            "run",
            "--pull",
            "never",
            "--rm",
            "--network",
            "none",
            "--tmpfs",
            "/pg",
            "--tmpfs",
            "/auth",
            "--mount",
            f"type=bind,source={ROOT / 'lab'},target=/lab,readonly",
            "--entrypoint",
            "/bin/bash",
            IMAGE,
            "-ec",
            (ROOT / "tools/direct_guards.sh").read_text(),
        ],
        timeout=90,
    )
    print(
        "PASS launcher guards, certificate reuse and mounted PostgreSQL secrets",
        flush=True,
    )


def main():
    run(["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE])
    print(f"Testing {PIN['release']['version']} in {PROJECT}", flush=True)
    guard_tests()
    try:
        original = qualify()
        print("Replacing all containers, retaining volumes", flush=True)
        compose("down", "--timeout", "60")
        if qualify() != original:
            raise RuntimeError(
                "Identity, broker CA or PostgreSQL cluster changed after replacement"
            )
        print(
            "PASS retained Core and Network identities, broker CA and PostgreSQL cluster"
        )
    except Exception:
        print(compose("ps", "-a", "--format", "{{.Service}} {{.Status}}", capture=True))
        raise
    finally:
        compose("down", "--timeout", "60", "--volumes")
        for resource in ("container", "volume", "network"):
            args = [
                "docker",
                resource,
                "ls",
                "-q",
                "--filter",
                "label=com.docker.compose.project=" + PROJECT,
            ]
            if resource == "container":
                args.append("-a")
            if run(args, capture=True):
                raise RuntimeError(f"Leftover {resource} for {PROJECT}")
        print("Cleaned up disposable project")


if __name__ == "__main__":
    main()
