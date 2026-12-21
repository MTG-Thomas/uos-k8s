"""Read-only subset of systemd1 on the disposable container's own bus."""

import os
from pathlib import Path
import signal
import socket
import subprocess
import sys

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

NAME = "org.freedesktop.systemd1"
ROOT = "/org/freedesktop/systemd1"
MANAGER = NAME + ".Manager"
UNIT = NAME + ".Unit"
SERVICE = NAME + ".Service"
PROPS = "org.freedesktop.DBus.Properties"
# The bridge forwards each peer pod's sd_notify STATUS here. The sender names
# only its authenticated role, never a unit.
STATUS = Path("/run/uos-status.sock")
STATUS_UNITS = {"network": "unifi.service", "identity": "ulp-go.service"}
# Seconds a listener must stay missing before its unit reads inactive. A peer
# whose health endpoint is briefly slow, such as ULP's /api/v2/info while
# Network is busy, would otherwise flip the unit. Each flip makes Core rewrite
# and reload nginx, which drops open browser connections. systemd likewise
# keeps a unit active while its process runs.
GRACE = 120


def settle(active, missing, present):
    """Return (active, missing seconds) after one tick. Activation is immediate."""
    if present:
        return True, 0
    missing += 1
    return active and missing < GRACE, missing


def error(kind, message):
    return dbus.exceptions.DBusException(message, name=kind)


class Unit(dbus.service.Object):
    def __init__(self, bus, name, port=None):
        self.name = name
        self.port = port
        self.active = False
        self.missing = 0
        self.status = ""
        self.path = ROOT + "/unit/" + name.replace("-", "_2d").replace(".", "_2e")
        super().__init__(bus, self.path)

    @dbus.service.method(
        "org.freedesktop.DBus.Introspectable",
        in_signature="",
        out_signature="s",
        path_keyword="path",
        connection_keyword="connection",
    )
    def Introspect(self, path, connection):
        xml = super().Introspect(path, connection)
        return xml.replace(
            "</node>",
            f"""
          <interface name="{UNIT}">
            <property name="Id" type="s" access="read"/>
            <property name="ActiveState" type="s" access="read"/>
            <property name="SubState" type="s" access="read"/>
          </interface>
          <interface name="{SERVICE}">
            <property name="StatusText" type="s" access="read"/>
          </interface></node>""",
        )

    @dbus.service.signal(PROPS, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changes, invalidated):
        pass

    def refresh(self, listeners):
        active, self.missing = settle(self.active, self.missing, self.port in listeners)
        if self.active != active:
            self.active = active
            state = self.GetAll(UNIT)
            print(self.name, state["ActiveState"])
            self.PropertiesChanged(
                UNIT, {k: state[k] for k in ("ActiveState", "SubState")}, []
            )

    def set_status(self, text):
        # Core reads StatusText as the service's JSON status, as from systemd.
        if text != self.status:
            self.status = text
            self.PropertiesChanged(SERVICE, {"StatusText": text}, [])

    @dbus.service.method(PROPS, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        if interface == SERVICE:
            return {"StatusText": self.status}
        if interface in (UNIT, ""):
            return {
                "Id": self.name,
                "Names": [self.name],
                "Description": self.name,
                "LoadState": "loaded",
                "ActiveState": "active" if self.active else "inactive",
                "SubState": "running" if self.active else "dead",
                "CanStart": False,
                "CanStop": False,
                "CanReload": False,
            }
        raise error("org.freedesktop.DBus.Error.UnknownInterface", "No such interface")

    @dbus.service.method(PROPS, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        values = self.GetAll(interface)
        if prop not in values:
            print("unsupported property", self.name, interface, prop)
            raise error("org.freedesktop.DBus.Error.UnknownProperty", prop)
        return values[prop]


class Manager(dbus.service.Object):
    def __init__(self, bus, units):
        self.units = units
        super().__init__(bus, ROOT)

    @dbus.service.method(MANAGER, in_signature="s", out_signature="o")
    def GetUnit(self, name):
        if name not in self.units:
            raise error(NAME + ".NoSuchUnit", "No such unit")
        return self.units[name].path

    @dbus.service.method(MANAGER, in_signature="s", out_signature="o")
    def LoadUnit(self, name):
        return self.GetUnit(name)

    @dbus.service.method(MANAGER, in_signature="", out_signature="")
    def Subscribe(self):
        pass

    @dbus.service.method(MANAGER, in_signature="", out_signature="")
    def Unsubscribe(self):
        pass

    @dbus.service.method(MANAGER, in_signature="", out_signature="a(ssssssouso)")
    def ListUnits(self):
        result = []
        for name, unit in self.units.items():
            props = unit.GetAll(UNIT)
            result.append(
                (
                    name,
                    name,
                    "loaded",
                    props["ActiveState"],
                    props["SubState"],
                    "",
                    unit.path,
                    0,
                    "",
                    "/",
                )
            )
        return result


def listeners():
    # Containers share the pod network but do not share a process namespace.
    ports = set()
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if table.exists():
            for line in table.read_text().splitlines()[1:]:
                fields = line.split()
                if fields[3] == "0A":  # TCP_LISTEN
                    ports.add(int(fields[1].split(":")[1], 16))
    if os.environ.get("BRIDGE_ROLE") == "core":
        for port in (8080, 9080):
            if not Path(f"/run/bridge-{port}").exists():
                ports.discard(port)
    return ports


def reap_helpers(core_pid):
    # As PID 1, reap daemonized children while leaving Popen in charge of Node.
    if os.getpid() == 1:
        for pid in Path("/proc/self/task/1/children").read_text().split():
            if int(pid) != core_pid:
                try:
                    os.waitpid(int(pid), os.WNOHANG)
                except ChildProcessError:
                    pass


def main():
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    owner = dbus.service.BusName(NAME, bus, do_not_queue=True)
    nginx = int(Path("/run/nginx.pid").read_text())
    units = {
        name: Unit(owner, name, port)
        for name, port in {
            "uos-agent.service": None,  # no agent in this experiment
            "ulp-go.service": 9080,
            "unifi.service": 8080,
            "nginx.service": 443,
            "unifi-core.service": 11081,
        }.items()
    }
    manager = Manager(owner, units)
    STATUS.unlink(missing_ok=True)
    status = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    status.bind(str(STATUS))
    STATUS.chmod(0o600)

    def receive(*_):
        try:
            role, _, text = status.recv(70000).partition(b"\n")
            unit = units.get(STATUS_UNITS.get(role.decode("ascii"), ""))
            if unit:
                unit.set_status(text.decode("utf-8"))
        except (OSError, UnicodeDecodeError):
            pass
        return True

    GLib.io_add_watch(status.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, receive)
    loop = GLib.MainLoop()
    with open("/tmp/core.log", "w") as log:
        child = subprocess.Popen(
            [sys.executable, "/lab/launch.py"], stdout=log, stderr=log
        )
        print("Core launched", child.pid)

        def tick():
            reap_helpers(child.pid)
            if (
                child.poll() is not None
                or not Path(f"/proc/{nginx}").exists()
                or not bus.get_is_connected()
            ):
                loop.quit()
                return False
            ports = listeners()
            for unit in units.values():
                unit.refresh(ports)
            return True

        GLib.timeout_add(1000, tick)
        stopping = False

        def stop():
            nonlocal stopping
            stopping = True
            # Keep serving D-Bus until Core has unsubscribed.
            if child.poll() is None:
                child.terminate()
            GLib.timeout_add_seconds(20, loop.quit)
            return False

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, stop)
        try:
            loop.run()
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            print("Core exited", child.returncode)
            try:
                os.kill(nginx, signal.SIGQUIT)
            except ProcessLookupError:
                pass
            manager.remove_from_connection()
    return int(not stopping)


if __name__ == "__main__":
    raise SystemExit(main())
