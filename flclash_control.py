#!/usr/bin/python3
import os
from pathlib import Path
import subprocess
import sys
import time

UNIT = "codex-lab-flclash.service"
APP = Path("/usr/share/FlClash/FlClash")
CORE = APP.with_name("FlClashCore")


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
    if action == "inspect":
        if not app:
            return 3
        proxy, items = menu(app[0])
        print(
            "PID",
            app[1],
            "owns 7890:",
            owns_listener(app[1]),
            "exit action:",
            bool(set(items) & {"退出", "Exit", "Quit"}),
        )
        return 0
    if action == "status":
        if not app:
            return 3
        return 0 if owns_listener(app[1]) else 3
    if action == "start":
        if app and owns_listener(app[1]):
            return 0
        if not app:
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
        return 0
    if action in ("stop", "quit") and app and (
        action == "quit" or owns_listener(app[1])
    ):
        proxy, items = menu(app[0])
        if action == "quit" or managed(app[1]):
            click(proxy, items, {"退出", "Exit", "Quit"})
        else:
            click(proxy, items, {"暂停", "停止", "Pause", "Stop"})
        for attempt in range(40):
            time.sleep(0.2)
            if action == "quit" or managed(app[1]):
                stopped = not Path(f"/proc/{app[1]}").exists()
            else:
                stopped = not owns_listener(app[1])
            if stopped:
                return 0
    return 4


if __name__ == "__main__":
    os.environ.setdefault(
        "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus"
    )
    sys.exit(main(sys.argv[1]))
