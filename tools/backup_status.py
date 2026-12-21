"""Read-only Longhorn backup evidence for the claims of the Talos UOS lab: six, seven with Network 11."""

import json
import subprocess
import sys

if __package__:
    from . import talos
else:
    import talos

LONGHORN_NS = "longhorn-system"


def collect(get=talos.get):
    talos.require(
        get("namespace", "kube-system")["metadata"]["uid"] == talos.SYSTEM_UID,
        "Wrong cluster",
    )
    claims = get("pvc", "-n", talos.NS)["items"]
    expected = {f"state-split-{role}-0" for role in talos.SIZES}
    names = {claim["metadata"]["name"] for claim in claims}
    # Network 11 adds its own database claim.
    talos.require(
        len(claims) == len(names)
        and names in (expected, expected | {"state-split-netdb-0"}),
        "Unexpected UOS claim set",
    )
    targets = {
        target["metadata"]["name"]: target.get("status", {}).get("available") is True
        for target in get("backuptargets.longhorn.io", "-n", LONGHORN_NS)["items"]
    }
    rows = []
    for claim in sorted(claims, key=lambda item: item["metadata"]["name"]):
        name = claim["metadata"]["name"]
        pv = claim["spec"]["volumeName"]
        talos.require(
            claim["status"]["phase"] == "Bound"
            and claim["spec"]["storageClassName"] == talos.SC,
            f"Unexpected claim state for {name}",
        )
        volume = get("volumes.longhorn.io", pv, "-n", LONGHORN_NS)
        status = volume["status"]
        linkage = status["kubernetesStatus"]
        talos.require(
            linkage["namespace"] == talos.NS and linkage["pvcName"] == name,
            f"Unexpected volume association for {name}",
        )
        target = volume["spec"].get("backupTargetName") or "default"
        rows.append(
            {
                "claim": name,
                "health": status.get("robustness"),
                "targetAvailable": targets.get(target, False),
                "lastBackupAt": status.get("lastBackupAt") or None,
                "backupRecorded": bool(status.get("lastBackup") and status.get("lastBackupAt")),
            }
        )
    return rows


def main():
    rows = collect()
    print(json.dumps(rows, indent=2))
    if not all(row["targetAvailable"] and row["backupRecorded"] for row in rows):
        sys.exit("Incomplete Longhorn backup evidence")
    print("All volumes report backups. Age, consistency, off-site retention and restore still need verification.")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Unable to verify backup metadata: {error}")
