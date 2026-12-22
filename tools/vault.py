"""Write a Secret's keys to the Azure Key Vault documents External Secrets reads.

Nothing here names a vault: the ExternalSecret and its SecretStore in the
cluster do. Each `dataFrom.extract` source is one JSON document of keys.
Values stay in memory and go to the vault in a request body, never on a
command line or on disk. Key Vault keeps the previous version.
"""

import base64
import json
import re
import shutil
import subprocess
import time
import urllib.request

if __package__:
    from . import talos
else:
    import talos

API = "api-version=7.4"
LIMIT = 25_000  # Key Vault refuses a value above 25 KB.


def owner(secret):
    """The ExternalSecret that owns this Secret, or None when it is hand-made."""
    names = [
        o["name"]
        for o in secret["metadata"].get("ownerReferences", [])
        if o["kind"] == "ExternalSecret"
    ]
    return names[0] if names else None


def token():
    return subprocess.run(
        [shutil.which("az") or "az", "account", "get-access-token",
         "--resource", "https://vault.azure.net", "--query", "accessToken", "-o", "tsv"],
        stdout=subprocess.PIPE, check=True, text=True,
    ).stdout.strip()


def call(url, bearer, body=None):
    request = urllib.request.Request(
        url, method="PUT" if body else "GET",
        data=json.dumps(body).encode() if body else None,
        headers={"Authorization": "Bearer " + bearer, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def merge(documents, changes):
    """Return only the documents these keys change. Each key has one home."""
    changed = {}
    for key, value in changes.items():
        homes = [name for name, document in documents.items() if key in document]
        talos.require(len(homes) == 1, f"{key} must be in exactly one vault document")
        if documents[homes[0]][key] != value:
            changed.setdefault(homes[0], dict(documents[homes[0]]))[key] = value
    for name, document in changed.items():
        talos.require(len(json.dumps(document)) <= LIMIT, f"{name} is too large for Key Vault")
    return changed


def save(ns, secret, changes, wait=90):
    """Store changed keys (base64, as in a Secret) and wait for the cluster copy."""
    name = secret["metadata"]["name"]
    source = talos.get("externalsecret", "-n", ns, owner(secret))
    store = talos.get("secretstore", "-n", ns, source["spec"]["secretStoreRef"]["name"])
    url = store["spec"]["provider"]["azurekv"]["vaultUrl"].rstrip("/")
    talos.require(re.fullmatch(r"https://[a-z0-9-]+\.vault\.azure\.net", url), "Unexpected vault")
    bearer = token()
    keys = [entry["extract"]["key"] for entry in source["spec"]["dataFrom"]]
    documents = {
        key: json.loads(call(f"{url}/secrets/{key}?{API}", bearer)["value"]) for key in keys
    }
    text = {k: base64.b64decode(v).decode() for k, v in changes.items()}
    for key, document in merge(documents, text).items():
        call(f"{url}/secrets/{key}?{API}", bearer,
             {"value": json.dumps(document), "contentType": "application/json"})
        print("stored a new version of", key, flush=True)
    talos.kube("-n", ns, "annotate", "externalsecret", owner(secret),
               f"force-sync={time.time_ns()}", "--overwrite")
    until = time.monotonic() + wait
    while time.monotonic() < until:
        data = talos.get("secret", "-n", ns, name)["data"]
        if all(data.get(k) == v for k, v in changes.items()):
            return
        time.sleep(2)
    raise RuntimeError(f"{name} did not receive the new values from the vault")
