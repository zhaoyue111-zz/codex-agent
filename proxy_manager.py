import paths
import fcntl
import hashlib
import http.client
import json
import math
import os
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
import time
from urllib.parse import urlsplit


class ProxyError(RuntimeError):
    pass


class NetworkError(ProxyError):
    pass


def clean_env():
    return {
        key: value
        for key, value in os.environ.items()
        if not key.lower().endswith("_proxy")
    }


def validate(config):
    if not isinstance(config, dict) or not isinstance(
        config.get("enabled", False), bool
    ):
        raise ValueError("proxy.enabled must be a boolean")
    if not config.get("enabled"):
        return
    if not isinstance(config.get("exclusive_shutdown", False), bool):
        raise ValueError("proxy.exclusive_shutdown must be a boolean")
    address = urlsplit(config["url"])
    if (
        address.scheme != "http"
        or address.hostname != "127.0.0.1"
        or not address.port
        or address.username is not None
        or address.path not in ("", "/")
        or address.query
        or address.fragment
    ):
        raise ValueError("proxy.url requires http://127.0.0.1:PORT")
    target = urlsplit(config["probe_url"])
    if (
        not target.hostname
        or target.username is not None
        or not (
            target.scheme == "https"
            or (target.scheme == "http" and target.hostname == "127.0.0.1")
        )
    ):
        raise ValueError("expected HTTPS probe URL without credentials")
    for key in (
        "startup_timeout",
        "probe_timeout",
        "backoff",
        "retry_seconds",
        "retry_cap",
        "attempts",
    ):
        if (
            type(config[key]) not in (int, float)
            or not math.isfinite(config[key])
            or config[key] <= 0
        ):
            raise ValueError(key)
    if type(config["attempts"]) is not int or config["attempts"] > 10:
        raise ValueError("attempts must be 1..10")
    for key in ("start", "stop", "status"):
        command = config[key]
        if not isinstance(command, list) or not all(
            isinstance(arg, str) and arg for arg in command
        ):
            raise ValueError("proxy commands must be argv arrays")
        if bool(command) != bool(config["start"]):
            raise ValueError("configure start, stop and status together")


@contextmanager
def locked(path):
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


class ProxyManager:
    def __init__(self, config):
        validate(config)
        self.config = config
        self.enabled = config.get("enabled", False)
        if not self.enabled:
            return
        self.port = urlsplit(config["url"]).port
        directory = paths.STATE / "proxy" / str(self.port)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mutex = directory / "lock"
        self.leases = directory / "leases"
        self.owner = directory / "owner.json"
        self.hold = directory / "keep-on"
        self.exclusive = config.get("exclusive_shutdown", False)
        controls = [config[key] for key in ("start", "stop", "status")]
        self.signature = hashlib.sha256(
            json.dumps([controls, self.exclusive]).encode()
        ).hexdigest()

    def claim(self, identity):
        temp = self.owner.with_suffix(".tmp")
        temp.write_text(json.dumps({"signature": self.signature, "listener": identity}))
        temp.replace(self.owner)

    def control(self, action, timeout=None):
        env = clean_env()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        try:
            result = subprocess.run(
                self.config[action],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=timeout or self.config["startup_timeout"],
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProxyError(f"proxy {action} failed: {exc}") from exc
        if result.returncode == 0:
            return True
        if action == "status" and result.returncode == 3:
            return False
        raise ProxyError(f"proxy {action} exit {result.returncode}")

    def listening(self):
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                return True
        except ConnectionRefusedError:
            return False
        except OSError as exc:
            raise NetworkError(str(exc)) from exc

    def identity(self):
        address = f"0100007F:{self.port:04X}"
        rows = [
            line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]
        ]
        sockets = [row[9] for row in rows if row[1] == address and row[3] == "0A"]
        busy = any(
            row[1] == address and row[3] not in ("0A", "06", "07") for row in rows
        )
        if len(sockets) != 1:
            return None, busy
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}:{sockets[0]}", busy

    def start(self):
        if self.listening():
            if self.exclusive and not self.hold.exists():
                identity, _ = self.identity()
                if not identity:
                    raise ProxyError("cannot identify dedicated IPv4 listener")
                self.claim(identity)
            return
        if not self.config["start"]:
            raise ProxyError(
                "代理未监听；请手动启动或在 config.yaml 设置独立代理的 start/stop/status"
            )
        if self.control("status"):
            raise ProxyError(
                "service already active but port unavailable; refusing to restart"
            )
        deadline = time.monotonic() + self.config["startup_timeout"]
        self.control("start")
        while time.monotonic() < deadline:
            if self.listening() and self.control(
                "status", max(0.01, deadline - time.monotonic())
            ):
                identity, _ = self.identity()
                if not identity:
                    raise ProxyError(
                        "cannot identify dedicated IPv4 listener; inspect manually"
                    )
                self.claim(identity)
                return
            time.sleep(0.15)
        raise NetworkError("proxy startup timed out; verify service manually")

    def check(self):
        target = urlsplit(self.config["probe_url"])
        for attempt in range(self.config["attempts"]):
            if attempt:
                time.sleep(self.config["backoff"] * 2 ** (attempt - 1))
            secure = target.scheme == "https"
            client = (
                http.client.HTTPSConnection if secure else http.client.HTTPConnection
            )
            connection = client(
                "127.0.0.1", self.port, timeout=self.config["probe_timeout"]
            )
            try:
                path = self.config["probe_url"]
                if secure:
                    connection.set_tunnel(target.hostname, target.port or 443)
                    path = (target.path or "/") + (
                        "?" + target.query if target.query else ""
                    )
                connection.request("HEAD", path, headers={"Connection": "close"})
                response = connection.getresponse()
                if 200 <= response.status < 400 or response.status in (401, 405):
                    return
                error = f"HTTP {response.status}"
            except (OSError, http.client.HTTPException) as exc:
                error = str(exc)
            finally:
                connection.close()
        raise NetworkError(f"proxy probe failed: {error}")

    def recover(self):
        if not self.enabled or not self.config["stop"]:
            return
        with locked(self.mutex), self.leases.open("a") as users:
            try:
                fcntl.flock(users, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if self.hold.exists():
                return
            if not self.owner.exists():
                return
            record = json.loads(self.owner.read_text())
            if record["signature"] != self.signature:
                return
            identity, busy = self.identity()
            if record["listener"] != identity:
                self.owner.unlink()
                return
            if busy and not self.exclusive:
                return
            if self.control("status") and (
                self.exclusive or self.identity() == (identity, False)
            ):
                self.control("stop")
                if self.identity()[0] == identity:
                    raise ProxyError(
                        "proxy stop returned but original listener remains"
                    )
                self.owner.unlink()

    @contextmanager
    def acquire(self):
        if not self.enabled:
            yield os.environ.copy(), ()
            return
        env = clean_env()
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = self.config["url"]
        try:
            with self.leases.open("a") as lease:
                with locked(self.mutex):
                    fcntl.flock(lease, fcntl.LOCK_SH)
                    self.start()
                self.check()
                yield env, (lease.fileno(),)
        finally:
            self.recover()
