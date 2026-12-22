"""Prepare and check unifi-directory beside Identity on the split console.

prepare   add a 64-hex `directory` password to the credentials Secret
check     the directory container is ready, answers Identity locally and Core
          over the bridge, and keeps its tables in its own database

Enable it with the release's usual values plus `--set directory.enabled=true`.
Only the db, core and identity pods restart. Turn it off the same way: its
role, database and the `directory` folder on the identity claim stay unused.
Never prints the password.
"""

import argparse
import base64
import json
import secrets
import subprocess

if __package__:
    from . import talos, talos_check, vault
else:
    import talos
    import talos_check
    import vault

SECRET = "uos-auth"
KEY = "directory"


def prepare(ns):
    talos.target()
    secret = talos.get("secret", "-n", ns, SECRET)
    if KEY in secret["data"]:
        print("PASS", SECRET, "already holds a directory password", flush=True)
        return
    talos.require(not vault.owner(secret), "Add the directory key to the vault instead")
    # Generated here and sent on stdin. Never printed or written to disk.
    # The replace carries the resourceVersion, so a concurrent change fails.
    secret["data"][KEY] = base64.b64encode(secrets.token_hex(32).encode()).decode()
    subprocess.run(
        [*talos.K, "-n", ns, "replace", "-f", "-"],
        input=json.dumps(secret).encode(), stdout=subprocess.DEVNULL, check=True,
    )
    print("PASS added a directory database password to", SECRET, flush=True)


def check(ns):
    talos.NS = ns
    talos.target()
    before = talos_check.state()
    talos.require(len(before["identity"]) > 4, "The identity pod runs no directory container")
    talos_check.verify_directory(talos_check.execute)
    talos.require(before == talos_check.state(), "Pods changed during verification")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["prepare", "check"])
    parser.add_argument("--namespace", default=talos.NS)
    args = parser.parse_args()
    {"prepare": prepare, "check": check}[args.action](args.namespace)


if __name__ == "__main__":
    main()
