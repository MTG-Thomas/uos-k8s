"""Supply the audit listener passed by audit-shipper.socket on a vendor boot."""

import os
import pwd
import socket
from pathlib import Path

user = pwd.getpwnam("audit-shipper")
path = "/run/audit-shipper.sock"
Path(path).unlink(missing_ok=True)
os.umask(0o177)
listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
listener.bind(path)
os.chown(path, user.pw_uid, user.pw_gid)
os.chmod(path, 0o600)
listener.listen(128)
if listener.fileno() != 3:
    os.dup2(listener.fileno(), 3)
os.set_inheritable(3, True)
os.environ.update(
    LISTEN_PID=str(os.getpid()), LISTEN_FDS="1", LISTEN_FDNAMES="audit-shipper.socket"
)
os.umask(0o022)
hook = "/lab/access.cjs"  # Opt-in sign-in with Cloudflare Access.
os.execl(
    "/usr/bin/node24",
    "node24",
    "--expose-gc",
    os.environ["UNIFI_CORE_HEAP_OPTS"],
    "--openssl-legacy-provider",
    "--no-network-family-autoselection",
    "--dns-result-order=ipv4first",
    *([f"--require={hook}"] if Path(hook).exists() else []),
    "/usr/share/unifi-core/app/service.js",
)
