#!/usr/bin/python3
import os
from pathlib import Path
import subprocess
import sys
import time
import json
import socket

UNIT = "codex-lab-flclash.service"
APP = Path("/usr/share/FlClash/FlClash")
CORE = APP.with_name("FlClashCore")
PORT = 7890


def identity(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return {"pid": int(pid), "start_time": stat[19], "exe": str(Path(f"/proc/{pid}/exe").resolve())}
    except (OSError, ValueError, IndexError):
        return None


def core_identities(pid):
    result = []
    tasks = Path(f"/proc/{pid}/task")
    if not tasks.exists():
        return result
    for thread in tasks.iterdir():
        try:
            children = (thread / "children").read_text().split()
        except OSError:
            continue
        for child in children:
            item = identity(child)
            if item and Path(item["exe"]) == CORE and item not in result:
                result.append(item)
    return result


def all_core_identities():
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        item = identity(proc.name)
        if item and Path(item["exe"]) == CORE:
            found.append(item)
    return found


def port_open():
    with socket.socket() as connection:
        connection.settimeout(0.2)
        return connection.connect_ex(("127.0.0.1", PORT)) == 0


def output(*args):
    return subprocess.check_output(args, text=True, timeout=4).strip()


def desktop():
    connections = []
    for row in output(
        "/usr/bin/busctl", "--user", "--no-legend", "--no-pager", "list"
    ).splitlines():
        fields = row.split()
        if len(fields) < 3 or fields[2] != "FlClash" or not fields[0].startswith(":"):
            continue
        if Path("/proc", fields[1], "exe").resolve() == APP:
            connections.append((fields[0], int(fields[1])))
    if not connections:
        return None
    if len(connections) != 1:
        raise RuntimeError("ambiguous desktop")
    return connections[0]


def menu(name):
    from gi.repository import Gio

    paths = output("/usr/bin/busctl", "--user", "--list", "tree", name).splitlines()
    (path,) = [
        item
        for item in paths
        if item.startswith("/org/ayatana/NotificationItem/") and item.endswith("/Menu")
    ]
    proxy = Gio.DBusProxy.new_for_bus_sync(
        Gio.BusType.SESSION,
        Gio.DBusProxyFlags.DO_NOT_AUTO_START,
        None,
        name,
        path,
        "com.canonical.dbusmenu",
        None,
    )
    proxy.set_default_timeout(3000)
    revision, layout = proxy.GetLayout("(iias)", 0, 1, ["label", "enabled", "visible"])
    items = {
        props.get("label"): number
        for number, props, children in layout[2]
        if props.get("enabled", True) and props.get("visible", True)
    }
    return proxy, items


def managed(pid):
    return output(
        "/usr/bin/systemctl", "--user", "show", UNIT, "-p", "MainPID", "--value"
    ) == str(pid)


def owns_listener(pid):
    rows = [line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]]
    listeners = [row[9] for row in rows if row[1] == "0100007F:1ED2" and row[3] == "0A"]
    if len(listeners) != 1:
        return False
    children = Path(f"/proc/{pid}/task/{pid}/children")
    if not children.parent.parent.exists():
        return False
    for thread in children.parent.parent.iterdir():
        try:
            for child in (thread / "children").read_text().split():
                proc = Path("/proc", child)
                if (proc / "exe").resolve() == CORE:
                    for fd in (proc / "fd").iterdir():
                        try:
                            if os.readlink(fd) == f"socket:[{listeners[0]}]":
                                return True
                        except FileNotFoundError:
                            continue
        except FileNotFoundError:
            continue
    return False


def click(proxy, items, labels):
    from gi.repository import GLib

    (number,) = [items[label] for label in labels if label in items]
    proxy.Event("(isvu)", number, "clicked", GLib.Variant("i", 0), 0)


def main(action):
    app = desktop()
    launched = False
    if action == "inspect":
        if not app:
            return 3
        proxy, items = menu(app[0])
        print(json.dumps({
            "desktop": identity(app[1]),
            "cores": core_identities(app[1]),
            "owns_listener": owns_listener(app[1]),
            "exit_action": bool(set(items) & {"退出", "Exit", "Quit"}),
            "systemd_managed": managed(app[1]),
        }, sort_keys=True))
        return 0
    if action == "status":
        if not app:
            return 3
        return 0 if owns_listener(app[1]) else 3
    if action == "start-dedicated":
        if app or port_open():
            return 7
        try:
            active = output("/usr/bin/systemctl", "--user", "is-active", UNIT)
        except subprocess.CalledProcessError:
            active = "inactive"
        if active == "active":
            return 7
        subprocess.run(
            [
                "/usr/bin/systemd-run", "--user", "--collect",
                "--service-type=exec", "--unit=" + UNIT, str(APP),
            ],
            check=True,
            timeout=6,
        )
        launched = True
        action = "start"
        app = None
    if action == "start":
        if app and owns_listener(app[1]):
            return 0
        if not app and not launched:
            subprocess.run(
                [
                    "/usr/bin/systemd-run",
                    "--user",
                    "--collect",
                    "--service-type=exec",
                    "--unit=" + UNIT,
                    str(APP),
                ],
                check=True,
                timeout=6,
            )
        activated = False
        for attempt in range(60):
            time.sleep(0.2)
            app = desktop()
            if not app:
                continue
            if owns_listener(app[1]):
                return 0
            if not activated and attempt >= 15:
                proxy, items = menu(app[0])
                labels = {"启动", "开始", "Start", "Resume", "恢复"}
                if labels.intersection(items):
                    click(proxy, items, labels)
                    activated = True
        return 5
    if action == "quit" and not app:
        return 4 if port_open() or all_core_identities() else 0
    if action in ("stop", "quit") and app and owns_listener(app[1]):
        target = identity(app[1])
        service_managed = managed(app[1])
        proxy, items = menu(app[0])
        # Re-read just before click so a recycled PID/new desktop is never targeted.
        if not target or identity(app[1]) != target:
            return 6
        if action == "quit":
            click(proxy, items, {"退出", "Exit", "Quit"})
        else:
            click(proxy, items, {"暂停", "停止", "Pause", "Stop"})
        for attempt in range(40):
            time.sleep(0.2)
            if action == "quit":
                gui_stopped = identity(app[1]) != target
                cores_stopped = not all_core_identities()
                listener_stopped = not port_open()
                unit_stopped = True
                if service_managed:
                    try:
                        unit_stopped = output(
                            "/usr/bin/systemctl", "--user", "is-active", UNIT
                        ) != "active"
                    except subprocess.CalledProcessError:
                        unit_stopped = True
                stopped = gui_stopped and cores_stopped and listener_stopped and unit_stopped
            else:
                stopped = not owns_listener(app[1])
            if stopped:
                return 0
    return 4


if __name__ == "__main__":
    os.environ.setdefault(
        "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus"
    )
    if len(sys.argv) > 2:
        PORT = int(sys.argv[2])
    sys.exit(main(sys.argv[1]))
