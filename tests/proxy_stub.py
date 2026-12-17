from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import subprocess
import sys
import time

action, directory, port = sys.argv[1:]
base = Path(directory)
online = base / "online"
stop = base / "halt"


def event(label):
    with (base / "proxy.log").open("a") as stream:
        print(label, time.time(), file=stream)


class Stub(BaseHTTPRequestHandler):
    def do_HEAD(self):
        assert self.path == "http://127.0.0.1/check"
        event("probe")
        self.send_response(503 if (base / "bad").exists() else 200)
        self.end_headers()


if action == "serve":
    with HTTPServer(("127.0.0.1", int(port)), Stub) as server:
        server.timeout = 0.03
        event("on")
        online.touch()
        end = time.monotonic() + 30
        while not stop.exists() and time.monotonic() < end and base.exists():
            server.handle_request()
    if base.exists():
        event("off")
        online.unlink(missing_ok=True)
elif action == "status":
    sys.exit(0 if online.exists() else 3)
elif action == "start":
    stop.unlink(missing_ok=True)
    subprocess.Popen(
        [sys.executable, __file__, "serve", directory, port],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
elif action == "stop":
    stop.touch()
    for attempt in range(100):
        if not online.exists():
            break
        time.sleep(0.02)
    else:
        sys.exit(1)
