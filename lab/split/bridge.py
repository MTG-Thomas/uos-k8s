"""Run one vendor service and connect only its named local endpoints over mTLS."""

import asyncio
from functools import partial
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import sys
import time

LOCAL = "127.0.0.1"
RPC = Path("/run/ulp-go/jsonrpc.sock")
PUBLIC = {
    "ca": Path("/etc/rabbitmq/ssl/root.cert"),
    "jwks": Path("/run/unifi-core/jwks.json"),
}
LIMIT = 65536
# systemd hands each service an sd_notify socket. The peer roles get an abstract
# one in their own pod, so the vendor's unprivileged users can write to it.
NOTIFY = "@uos-notify"
# Core's D-Bus adapter publishes forwarded status as the unit's StatusText.
STATUS = "/run/uos-status.sock"
FEATURES = "/v2/api/site/default/features?includeSystemFeatures=true"


def context(server):
    ctx = ssl.create_default_context(
        ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH,
        cafile="/peer/ca.crt",
    )
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_cert_chain("/peer/identity.pem")
    return ctx


def allowed(cert, roles):
    # This issuer signs exactly one DNS name per role in a single lab.
    return any(
        cert.get("subjectAltName") == (("DNS", role + ".uos"),) for role in roles
    )


def validate(name, data):
    if not data or len(data) > LIMIT:
        raise ValueError("Invalid public file size")
    if name == "ca":
        if data.count(b"-----BEGIN ") != 1 or not data.strip().endswith(
            b"-----END CERTIFICATE-----"
        ):
            raise ValueError("Expected one public certificate")
        ssl.PEM_cert_to_DER_cert(data.decode("ascii"))
    else:
        obj = json.loads(data)
        if (
            not isinstance(obj, dict)
            or set(obj) != {"keys"}
            or not isinstance(obj["keys"], list)
            or not obj["keys"]
        ):
            raise ValueError("Expected public JWKS")
        for key in obj["keys"]:
            if (
                not isinstance(key, dict)
                or key.get("kty") != "RSA"
                or set(key)
                != {
                    "alg",
                    "e",
                    "kid",
                    "kty",
                    "n",
                    "use",
                }
            ):
                raise ValueError("Unexpected public key fields")
    return data


def role_of(cert):
    names = (cert or {}).get("subjectAltName", ())
    if len(names) == 1 and names[0][0] == "DNS" and names[0][1].endswith(".uos"):
        return names[0][1].removesuffix(".uos")
    return None


def status_of(datagram):
    """Return the last STATUS= value of one sd_notify datagram, if any."""
    status = None
    for line in datagram.split(b"\n"):
        if line.startswith(b"STATUS="):
            status = line.removeprefix(b"STATUS=")
    if status is not None:
        status.decode("utf-8")
    return status


# Limits for opening one connection, in seconds. Nothing is sent before it opens,
# so opening again never repeats a request. Callers allow 10 seconds or more.
LOOKUP, CONNECT, DIAL = 1.5, 4, 8
PAUSES = (0.2, 0.5, None)
ADDRESSES, LOOKUPS, REPORTED = {}, {}, {}


async def address(host, port):
    """Look a peer up, or reuse the last address that worked while DNS fails.

    A reused address may belong to another pod by now. TLS still requires the
    peer's own certificate, so the wrong pod never receives a request.
    """
    if host not in LOOKUPS:  # Share one lookup, which holds a thread, per peer.
        loop = asyncio.get_running_loop()
        task = loop.create_task(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        LOOKUPS[host] = task

        def done(task):
            LOOKUPS.pop(host, None)
            if not task.cancelled():
                task.exception()

        task.add_done_callback(done)
    try:
        async with asyncio.timeout(LOOKUP if host in ADDRESSES else None):
            found = await asyncio.shield(LOOKUPS[host])
        return found[0][4][0]
    except OSError:
        if host not in ADDRESSES:
            raise
        return ADDRESSES[host]


async def dial(ctx, release, role, port):
    host = f"{release}-{role}"
    try:
        async with asyncio.timeout(DIAL):
            for pause in PAUSES:
                try:
                    ip = await address(host, port)
                    async with asyncio.timeout(CONNECT):
                        streams = await asyncio.open_connection(
                            ip, port, ssl=ctx, server_hostname=role + ".uos"
                        )
                    ADDRESSES[host] = ip
                    return streams
                except OSError:
                    if pause is None:
                        raise
                await asyncio.sleep(pause)
    except OSError as error:
        now = time.monotonic()
        if now - REPORTED.get(host, -60) >= 60:
            REPORTED[host] = now
            print("Bridge cannot reach", role, type(error).__name__, flush=True)
        raise


async def synchronize(connect, name, ready):
    """Transfer one fixed public file. Never accept a pathname from a peer."""
    path = PUBLIC[name]
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            reader, writer = await connect()
            try:
                async with asyncio.timeout(5):
                    size = int.from_bytes(await reader.readexactly(4), "big")
                    if not 0 < size <= LIMIT:
                        raise ValueError("Invalid size")
                    data = validate(name, await reader.readexactly(size))
            finally:
                writer.close()
            if not path.exists() or path.read_bytes() != data:
                temp = path.with_suffix(".new")
                temp.write_bytes(data)
                temp.chmod(0o644)
                temp.replace(path)
            ready.set()
        except (OSError, ValueError, asyncio.IncompleteReadError):
            pass  # The producer may still be starting or restarting.
        await asyncio.sleep(5 if ready.is_set() else 1)


async def copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def handle(connect, link, reader, writer):
    """One TLS stream per local connection. Never replay a failed request."""
    try:
        if link:
            if not allowed(writer.get_extra_info("peercert"), link["from"]):
                return
            endpoint = link["to"]
            if endpoint == "notify":
                await receive_status(role_of(writer.get_extra_info("peercert")), reader)
                return
            if endpoint in PUBLIC:
                data = validate(endpoint, PUBLIC[endpoint].read_bytes())
                writer.write(len(data).to_bytes(4, "big") + data)
                await writer.drain()
                return
            if endpoint == "rpc":
                other, peer = await asyncio.open_unix_connection(RPC)
            else:
                other, peer = await asyncio.open_connection(LOCAL, endpoint)
        else:
            other, peer = await connect()
        tasks = [
            asyncio.create_task(copy(reader, peer)),
            asyncio.create_task(copy(other, writer)),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            peer.close()
    except (OSError, ValueError):
        pass  # The caller sees EOF and owns reconnection.
    finally:
        writer.close()


LATEST = {}


async def receive_status(role, reader):
    """Keep the newest status per peer role. Never accept a unit name."""
    while True:
        try:
            size = int.from_bytes(await reader.readexactly(4), "big")
        except asyncio.IncompleteReadError:
            return
        if not 0 < size <= LIMIT:
            raise ValueError("Invalid status size")
        data = await reader.readexactly(size)
        data.decode("utf-8")
        LATEST[role] = data


async def publish_status():
    # Resend so a restarted adapter learns the current status. It ignores repeats.
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.setblocking(False)
    try:
        while True:
            for role, data in list(LATEST.items()):
                try:
                    sock.sendto(role.encode() + b"\n" + data, STATUS)
                except OSError:
                    pass  # The adapter may still be starting or restarting.
            await asyncio.sleep(2)
    finally:
        sock.close()


async def forward_status(connect):
    """Relay this pod's sd_notify STATUS to Core, newest value only."""
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind("\0" + NOTIFY[1:])
    sock.setblocking(False)
    latest, changed = None, asyncio.Event()

    async def read():
        nonlocal latest
        while True:
            try:
                status = status_of(await loop.sock_recv(sock, LIMIT + 4096))
            except (OSError, UnicodeDecodeError):
                continue
            if status is not None and 0 < len(status) <= LIMIT:
                latest = status
                changed.set()

    async def send():
        while True:
            try:
                reader, writer = await connect()
                # Core never writes. EOF means it restarted and needs the value again.
                closed = asyncio.create_task(reader.read())
                try:
                    sent = None
                    while not closed.done():
                        if latest is not None and latest != sent:
                            sent = latest
                            writer.write(len(sent).to_bytes(4, "big") + sent)
                            await writer.drain()
                        changed.clear()
                        if latest == sent:
                            waiting = asyncio.create_task(changed.wait())
                            await asyncio.wait(
                                {waiting, closed}, return_when=asyncio.FIRST_COMPLETED
                            )
                            waiting.cancel()
                finally:
                    closed.cancel()
                    writer.close()
            except (OSError, asyncio.TimeoutError):
                pass  # Core may still be starting. Resend the newest value later.
            await asyncio.sleep(1)

    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(read())
            tasks.create_task(send())
    finally:
        sock.close()


def request(conns, port, path):
    # Reuse one keep-alive connection per port. Retry once if the server closed it.
    for _ in range(2):
        conn = conns.setdefault(port, http.client.HTTPConnection(LOCAL, port, timeout=3))
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            response.read()
            return response.status
        except (OSError, http.client.HTTPException):
            conns.pop(port).close()
    return None


async def keep_warm():
    """Refresh Network's timezone cache only while Core's feature cache is warm.

    Network caches the console timezone for 15 minutes and refreshes it under a
    lock by calling Core's internal /api/system. Core caches Network's features
    for five minutes. When Core's copy is cold, that call asks Network for its
    features again and waits on the same lock until a 40-second timeout. Each
    pass first lets Core refill its copy, which is safe while Network's value is
    still valid, then touches Network's cache while Core's copy is warm. The
    two caches can still expire within the same pass. See docs/talos.md.
    """
    conns, healthy = {}, None
    while True:
        core = await asyncio.to_thread(request, conns, 11081, "/api/system")
        network = await asyncio.to_thread(request, conns, 8081, FEATURES)
        ok = core == 200 and network == 200
        if ok != healthy:
            print("Feature cache refresh", "running" if ok else "waiting", flush=True)
            healthy = ok
        await asyncio.sleep(1)


def available(port, path):
    conn = http.client.HTTPConnection(LOCAL, port, timeout=10)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            return False
        info = json.load(response)
        if not isinstance(info, dict) or not info:
            return False
        if port == 8081:
            meta = info.get("meta")
            return isinstance(meta, dict) and meta.get("server_running") is True
        return True
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return False
    finally:
        conn.close()


async def monitor(port, path, unit):
    # A loopback bridge can listen even when its upstream has disappeared.
    marker = Path(f"/run/bridge-{unit}")
    while True:
        if await asyncio.to_thread(available, port, path):
            marker.touch()
        else:
            marker.unlink(missing_ok=True)
        await asyncio.sleep(2)


async def serve(role, release, command):
    routes = json.loads(Path("/bridge/links.json").read_text())
    server, client = context(True), context(False)
    servers, waits = [], []
    notify = False
    async with asyncio.TaskGroup() as tasks:
        for target, links in routes.items():
            for port, link in links.items():
                if "to" not in link:  # Native database connection.
                    continue
                endpoint = link["to"]
                if role == target:
                    servers.append(
                        await asyncio.start_server(
                            partial(handle, None, link),
                            "0.0.0.0",
                            int(port),
                            ssl=server,
                            ssl_handshake_timeout=5,
                        )
                    )
                if role not in link["from"]:
                    continue
                connect = partial(dial, client, release, target, int(port))
                accept = partial(handle, connect, None)
                if endpoint == "notify":
                    tasks.create_task(forward_status(connect))
                    notify = True
                elif endpoint in PUBLIC:
                    ready = asyncio.Event()
                    waits.append(ready)
                    tasks.create_task(synchronize(connect, endpoint, ready))
                elif endpoint == "rpc":
                    RPC.parent.mkdir(parents=True, exist_ok=True)
                    RPC.unlink(missing_ok=True)
                    servers.append(await asyncio.start_unix_server(accept, RPC))
                    RPC.chmod(0o600)
                else:
                    servers.append(await asyncio.start_server(accept, LOCAL, endpoint))
        if role == "core":
            tasks.create_task(monitor(9080, "/api/v2/info", 9080))
            tasks.create_task(monitor(8081, "/status", 8080))
            tasks.create_task(publish_status())
        if role == "network":
            tasks.create_task(keep_warm())
        print("Bridge listening for", role, flush=True)
        for ready in waits:
            await ready.wait()
        print("Starting", role, flush=True)
        env = os.environ | {"NOTIFY_SOCKET": NOTIFY} if notify else None
        child = subprocess.Popen(command, env=env)
        try:
            while child.poll() is None:
                # PID 1 also adopts the vendor's daemonized helpers.
                for pid in Path("/proc/self/task/1/children").read_text().split():
                    if int(pid) != child.pid:
                        try:
                            os.waitpid(int(pid), os.WNOHANG)
                        except ChildProcessError:
                            pass
                await asyncio.sleep(0.5)
            raise RuntimeError(f"{role} exited with status {child.returncode}")
        finally:
            if child.poll() is None:
                child.terminate()
                await asyncio.to_thread(child.wait, 60)
            for listener in servers:
                listener.close()


async def main():
    asyncio.get_running_loop().add_signal_handler(
        signal.SIGTERM, asyncio.current_task().cancel
    )
    try:
        await serve(os.environ["BRIDGE_ROLE"], os.environ["RELEASE"], sys.argv[1:])
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    asyncio.run(main())
