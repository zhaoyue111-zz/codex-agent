"""Lease based lifecycle management for the local Codex proxy.

The process that started a proxy and the authority to stop it are deliberately
separate concepts.  ``managed`` mode is an explicit grant to adopt a manually
started instance; ``shared`` never adopts it, while ``dedicated`` refuses an
unowned listener.
"""

import paths
import fcntl
import hashlib
import http.client
import json
import math
import os
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
from pathlib import Path
import re
import socket
import subprocess
import sys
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
    controller = config.get("controller", {})
    if not isinstance(controller, dict):
        raise ValueError("proxy.controller must be a mapping")
    if "auto_discover" in controller and not isinstance(controller["auto_discover"], bool):
        raise ValueError("proxy.controller.auto_discover must be a boolean")
    if "url" in controller and controller["url"] is not None and not isinstance(controller["url"], str):
        raise ValueError("proxy.controller.url must be a string")
    if "secret_file" in controller and (
        not isinstance(controller["secret_file"], str) or not controller["secret_file"]
    ):
        raise ValueError("proxy.controller.secret_file must be a non-empty private filename")
    for key, default, minimum, maximum in (
        ("delay_timeout_ms", 2500, 100, 30000),
        ("delay_concurrency", 4, 1, 8),
        ("delay_total_timeout_seconds", 15, 1, 120),
        ("selection_timeout_seconds", 40, 2, 300),
        ("selection_probe_timeout_seconds", 5, 1, 30),
    ):
        value = controller.get(key, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"proxy.controller.{key} must be {minimum}..{maximum}")
    network = config.get("network_recovery", {})
    if not isinstance(network, dict):
        raise ValueError("proxy.network_recovery must be a mapping")
    for key, default, minimum, maximum in (
        ("error_threshold", 5, 2, 100),
        ("error_window_seconds", 45, 1, 3600),
        ("terminate_grace_seconds", 2, 1, 15),
    ):
        value = network.get(key, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"proxy.network_recovery.{key} must be {minimum}..{maximum}")
    mode = config.get("mode")
    if mode is None:
        legacy = config.get("exclusive_shutdown", False)
        if not isinstance(legacy, bool):
            raise ValueError("proxy.exclusive_shutdown must be a boolean")
        mode = "managed" if legacy else "shared"
    if mode not in ("shared", "managed", "dedicated"):
        raise ValueError("proxy.mode must be shared, managed or dedicated")
    for key in ("close_after_codex", "restart_for_next_codex"):
        if key in config and not isinstance(config[key], bool):
            raise ValueError(f"proxy.{key} must be a boolean")
    if "builtin_control" in config and not isinstance(config["builtin_control"], bool):
        raise ValueError("proxy.builtin_control must be a boolean")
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
    configured = bool(config.get("start"))
    for key in ("start", "stop", "status"):
        command = config.get(key, [])
        if not isinstance(command, list) or not all(
            isinstance(arg, str) and arg for arg in command
        ):
            raise ValueError("proxy commands must be argv arrays")
        if bool(command) != configured:
            raise ValueError("configure start, stop and status together")


@contextmanager
def locked(path):
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _proc_identity(pid):
    """Return PID-reuse-resistant process identity, or None if it disappeared."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        # comm may contain spaces and parentheses; fields after the final ')' start at 3.
        fields = stat.rsplit(")", 1)[1].split()
        return {
            "pid": int(pid),
            "start_time": fields[19],
            "exe": str(Path(f"/proc/{pid}/exe").resolve()),
        }
    except (OSError, IndexError, ValueError):
        return None


class ProxyManager:
    def __init__(self, config):
        validate(config)
        self.config = config
        self.enabled = config.get("enabled", False)
        if not self.enabled:
            return
        self.mode = config.get("mode")
        if self.mode is None:
            self.mode = "managed" if config.get("exclusive_shutdown") else "shared"
        self.close_after = config.get("close_after_codex", True)
        self.restart = config.get("restart_for_next_codex", True)
        # Kept for old callers; managed and dedicated both have lifecycle authority.
        self.exclusive = self.mode in ("managed", "dedicated")
        self.port = urlsplit(config["url"]).port
        self.builtin_control = False
        if not any(config.get(key) for key in ("start", "stop", "status")) and config.get("builtin_control", True):
            controller = str(Path(__file__).resolve().with_name("flclash_control.py"))
            self.builtin_control = True
            self.config = dict(config)
            self.config.update({
                "start": [sys.executable, "-I", controller, "start-dedicated" if self.mode == "dedicated" else "start", str(self.port)],
                "stop": [sys.executable, "-I", controller, "quit", str(self.port)],
                "status": [sys.executable, "-I", controller, "status", str(self.port)],
                "inspect": [sys.executable, "-I", controller, "inspect", str(self.port)],
            })
        self.directory = paths.STATE / "proxy" / str(self.port)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.mutex = self.directory / "lock"
        self.leases = self.directory / "leases"
        self.lease_directory = self.directory / "active-leases"
        self.lease_directory.mkdir(exist_ok=True)
        self.owner = self.directory / "owner.json"
        self.hold = self.directory / "keep-on"
        self.events = self.directory / "events.jsonl"
        self.active_token = None
        selection = config.get("controller", {}) or {}
        if not isinstance(selection, dict):
            raise ValueError("proxy.controller must be a mapping")
        for key, default, minimum, maximum in (
            ("delay_timeout_ms", 2500, 100, 30000),
            ("delay_concurrency", 4, 1, 8),
            ("delay_total_timeout_seconds", 15, 1, 120),
            ("selection_timeout_seconds", 40, 2, 300),
            ("selection_probe_timeout_seconds", 5, 1, 30),
        ):
            value = selection.get(key, default)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"proxy.controller.{key} must be {minimum}..{maximum}")
        self.selection_config = selection
        controls = [self.config[key] for key in ("start", "stop", "status")]
        self.signature = hashlib.sha256(
            json.dumps([controls, self.mode], sort_keys=True).encode()
        ).hexdigest()

    def verify_flclash_listener(self, identity):
        if not self.builtin_control:
            return
        try:
            result = subprocess.run(
                self.config["inspect"], stdin=subprocess.DEVNULL,
                capture_output=True, text=True,
                timeout=self.config["startup_timeout"], env=clean_env(),
            )
            details = json.loads(result.stdout) if result.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise ProxyError(f"cannot verify FlClash listener ownership: {exc}") from exc
        process = identity.get("process") if identity else None
        if not details.get("owns_listener") or not process or not any(
            core == process for core in details.get("cores", [])
        ):
            raise ProxyError("configured proxy port is not owned by the inspected FlClashCore")

    def log(self, action, outcome, **detail):
        event = {
            "time": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(),
            "action": action,
            "outcome": outcome,
            "mode": self.mode,
            **detail,
        }
        with self.events.open("a") as stream:
            stream.write(json.dumps(event, sort_keys=True) + "\n")

    def _socket_rows(self):
        address = f"0100007F:{self.port:04X}"
        try:
            rows = [
                line.split()
                for line in Path("/proc/net/tcp").read_text().splitlines()[1:]
            ]
        except OSError:
            return [], False
        listeners = [row[9] for row in rows if row[1] == address and row[3] == "0A"]
        busy = any(
            row[1] == address and row[3] not in ("0A", "06", "07") for row in rows
        )
        return listeners, busy

    def _socket_process(self, inode):
        target = f"socket:[{inode}]"
        matches = []
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                for fd in (proc / "fd").iterdir():
                    try:
                        if os.readlink(fd) == target:
                            matches.append(int(proc.name))
                            break
                    except OSError:
                        continue
            except (OSError, ValueError):
                continue
        identities = [item for pid in matches if (item := _proc_identity(pid))]
        return identities[0] if len(identities) == 1 else None

    def identity(self):
        listeners, busy = self._socket_rows()
        if len(listeners) != 1:
            return None, busy
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        process = self._socket_process(listeners[0])
        identity = {"boot_id": boot, "socket_inode": listeners[0], "process": process}
        return identity, busy

    @staticmethod
    def same_identity(left, right):
        if not left or not right:
            return False
        if left.get("boot_id") != right.get("boot_id"):
            return False
        lp, rp = left.get("process"), right.get("process")
        if lp and rp:
            return lp == rp
        return left.get("socket_inode") == right.get("socket_inode")

    def claim(self, identity, started_by_agent):
        record = {
            "signature": self.signature,
            "listener": identity,
            "mode": self.mode,
            "started_by_agent": bool(started_by_agent),
            "lifecycle_authorized": self.mode in ("managed", "dedicated"),
            "claimed_at": time.time(),
        }
        temp = self.owner.with_suffix(f".{os.getpid()}.tmp")
        temp.write_text(json.dumps(record, sort_keys=True))
        temp.replace(self.owner)
        self.log("claim", "ok", started_by_agent=bool(started_by_agent), identity=identity)

    def _record(self):
        try:
            value = json.loads(self.owner.read_text())
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def _live_lease_records(self):
        """Remove crash-stale lease records and return live users.

        The flock is the synchronization primitive; PID/start-time records make
        ownership observable and defend against platforms/filesystems with
        surprising flock conversion behaviour.
        """
        live = []
        for path in self.lease_directory.glob("*.json"):
            try:
                record = json.loads(path.read_text())
                process = record["process"]
            except (OSError, ValueError, KeyError, TypeError):
                path.unlink(missing_ok=True)
                continue
            if _proc_identity(process.get("pid")) != process:
                path.unlink(missing_ok=True)
                self.log("lease_recovery", "removed_stale", lease=path.name)
            else:
                live.append(record)
        return live

    def control(self, action, timeout=None):
        env = clean_env()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        self.log("control", "begin", command=action)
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
            self.log("control", "error", command=action, error=str(exc))
            raise ProxyError(f"proxy {action} failed: {exc}") from exc
        if result.returncode == 0:
            self.log("control", "ok", command=action)
            return True
        if action == "status" and result.returncode == 3:
            self.log("control", "inactive", command=action)
            return False
        self.log("control", "error", command=action, returncode=result.returncode)
        raise ProxyError(f"proxy {action} exit {result.returncode}")

    def listening(self):
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                return True
        except ConnectionRefusedError:
            return False
        except OSError as exc:
            raise NetworkError(str(exc)) from exc

    def start(self):
        if self.listening():
            identity, _ = self.identity()
            if not identity or not identity.get("process"):
                raise ProxyError("cannot establish listener PID/start-time/path identity")
            if self.mode in ("managed", "dedicated"):
                self.verify_flclash_listener(identity)
            record = self._record()
            if self.mode == "dedicated" and not (
                record and self.same_identity(record.get("listener"), identity)
            ):
                raise ProxyError("dedicated proxy port is occupied by an unowned instance")
            if self.mode == "managed":
                self.claim(identity, False)
            self.log("start", "already_running", identity=identity)
            return False
        if not self.restart and (self.directory / "last-shutdown.json").exists():
            raise ProxyError("proxy.restart_for_next_codex is false; manually start FlClash or enable automatic restart")
        if not self.config["start"]:
            raise ProxyError(
                "代理未监听；请手动启动或设置 proxy.start/stop/status"
            )
        if self.control("status"):
            raise ProxyError("proxy reports active but configured port is unavailable")
        deadline = time.monotonic() + self.config["startup_timeout"]
        self.control("start")
        while time.monotonic() < deadline:
            if self.listening() and self.control(
                "status", max(0.01, deadline - time.monotonic())
            ):
                identity, _ = self.identity()
                if not identity or not identity.get("process"):
                    raise ProxyError("cannot establish started proxy identity")
                self.claim(identity, True)
                self.log("start", "ok", identity=identity)
                return True
            time.sleep(0.15)
        self.log("start", "timeout")
        raise NetworkError("proxy startup timed out; verify service manually")

    def check(self, *, attempts=None, probe_timeout=None):
        target = urlsplit(self.config["probe_url"])
        error = "not attempted"
        tries = self.config["attempts"] if attempts is None else attempts
        timeout = self.config["probe_timeout"] if probe_timeout is None else probe_timeout
        for attempt in range(tries):
            if attempt:
                time.sleep(self.config["backoff"] * 2 ** (attempt - 1))
            secure = target.scheme == "https"
            client = http.client.HTTPSConnection if secure else http.client.HTTPConnection
            connection = client("127.0.0.1", self.port, timeout=timeout)
            try:
                path = self.config["probe_url"]
                if secure:
                    connection.set_tunnel(target.hostname, target.port or 443)
                    path = (target.path or "/") + ("?" + target.query if target.query else "")
                connection.request("HEAD", path, headers={"Connection": "close"})
                response = connection.getresponse()
                if 200 <= response.status < 400 or response.status in (401, 405):
                    self.log("probe", "ok", status=response.status)
                    return
                error = f"HTTP {response.status}"
            except (OSError, http.client.HTTPException) as exc:
                error = str(exc)
            finally:
                connection.close()
        self.log("probe", "error", error=error)
        raise NetworkError(f"proxy probe failed: {error}")

    @staticmethod
    def _candidate_delay(controller, candidate, probe_url, timeout_ms):
        try:
            delay = controller.delay(candidate["node"], probe_url, timeout_ms)
            if type(delay) is not int or delay <= 0 or delay > 65535:
                raise ValueError("invalid delay result")
            return delay, None
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def _other_active_leases(self):
        own_name = self.active_token.name if self.active_token else None
        return [record for record in self._live_lease_records()
                if record.get("lease") != own_name]

    @staticmethod
    def _confirmed_path(proxies, candidate):
        for group, member in candidate["path"]:
            item = proxies.get(group, {})
            if (not isinstance(item, dict)
                    or str(item.get("type", "")).casefold() != "selector"
                    or item.get("now") != member):
                return False
        return bool(candidate["path"] and candidate["path"][-1][1] == candidate["node"])

    def select_best_node(self, reason, stop_requested=None):
        """Actively test and select a Japan/Singapore node on the real OpenAI route."""
        if not self.enabled:
            return False
        from mihomo_control import (
            ControllerError,
            MihomoController,
            find_openai_route_roots,
            resolve_controller,
            route_candidates,
        )

        with locked(self.mutex):
            if stop_requested and stop_requested():
                self.log("node_selection", "cancelled_user_stop", reason=reason)
                return False
            others = self._other_active_leases()
            if others:
                self.log("node_selection", "deferred_active_calls", reason=reason,
                         active_calls=len(others), policy="do_not_switch_shared_route")
                return False
            endpoint, detail = resolve_controller(
                {"controller": self.selection_config}, persist_secret=True
            )
            if endpoint is None:
                self.log("node_selection", "controller_unavailable", reason=reason,
                         detail=detail)
                return False
            controller = MihomoController(
                endpoint,
                timeout=min(5.0, float(self.selection_config.get("selection_probe_timeout_seconds", 5))),
            )
            started = time.monotonic()
            deadline = started + self.selection_config.get("selection_timeout_seconds", 40)

            def set_request_budget():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ControllerError("node selection total timeout")
                controller.timeout = min(
                    float(self.selection_config.get("selection_probe_timeout_seconds", 5)),
                    remaining,
                )

            try:
                set_request_budget()
                proxies = controller.proxies()
                set_request_budget()
                rules = controller.rules()
                try:
                    set_request_budget()
                    connections = controller.connections()
                except ControllerError as exc:
                    if time.monotonic() >= deadline:
                        self.log("node_selection", "selection_total_timeout", reason=reason,
                                 phase="route_discovery")
                        return False
                    connections = []
                    self.log("node_selection", "connections_unavailable", reason=reason,
                             detail=str(exc))
            except ControllerError as exc:
                outcome = "selection_total_timeout" if time.monotonic() >= deadline else "controller_query_failed"
                self.log("node_selection", outcome, reason=reason,
                         phase="route_discovery", detail=str(exc))
                return False

            roots, evidence = find_openai_route_roots(proxies, rules, connections)
            candidates = route_candidates(proxies, roots)
            self.log("node_selection", "candidates_discovered", reason=reason,
                     route_groups=roots, route_evidence=evidence,
                     candidate_count=len(candidates))
            if not candidates:
                self.log("node_selection", "no_regional_route_candidates", reason=reason,
                         route_groups=roots)
                return False

            delays = {}
            concurrency = self.selection_config.get("delay_concurrency", 4)
            delay_total = self.selection_config.get("delay_total_timeout_seconds", 15)
            delay_timeout = self.selection_config.get("delay_timeout_ms", 2500)
            executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="mihomo-delay")
            futures = {
                executor.submit(self._candidate_delay, controller, item,
                                self.config["probe_url"], delay_timeout): item
                for item in candidates
            }
            pending = set(futures)
            delay_deadline = min(deadline, time.monotonic() + delay_total)
            try:
                while pending and time.monotonic() < delay_deadline:
                    if stop_requested and stop_requested():
                        self.log("node_selection", "cancelled_user_stop", reason=reason,
                                 tested=len(delays))
                        return False
                    done, pending = wait(
                        pending,
                        timeout=min(0.2, max(0, delay_deadline - time.monotonic())),
                        return_when=FIRST_COMPLETED,
                    )
                    for future in done:
                        item = futures[future]
                        try:
                            delay, failure = future.result()
                        except Exception as exc:
                            delay, failure = None, f"{type(exc).__name__}: {exc}"
                        delays[id(item)] = (delay, failure)
                        self.log("node_candidate_test", "ok" if delay else "failed",
                                 reason=reason, node=item["node"], delay_ms=delay,
                                 error=failure, test="mihomo_delay")
                if pending:
                    self.log("node_selection", "delay_total_timeout", reason=reason,
                             tested=len(delays), candidate_count=len(candidates),
                             timeout_seconds=delay_total)
            finally:
                for future in futures:
                    if not future.done():
                        future.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
            ordered = [item for item in candidates
                       if delays.get(id(item), (None, None))[0] is not None]
            ordered.sort(key=lambda item: (delays[id(item)][0], item["node"]))
            if not ordered:
                self.log("node_selection", "all_candidates_invalid", reason=reason,
                         candidate_count=len(candidates))
                return False

            for item in ordered:
                if stop_requested and stop_requested():
                    self.log("node_selection", "cancelled_user_stop", reason=reason,
                             tested=len(ordered))
                    return False
                if time.monotonic() >= deadline:
                    self.log("node_selection", "selection_total_timeout", reason=reason,
                             remaining_candidates=len(ordered))
                    return False
                delay, _ = delays[id(item)]
                try:
                    for group, member in item["path"]:
                        set_request_budget()
                        controller.select(group, member)
                    set_request_budget()
                    fresh = controller.proxies()
                    if not self._confirmed_path(fresh, item):
                        raise ControllerError("selected group chain did not confirm the requested node")
                    remaining = max(0.2, deadline - time.monotonic())
                    target_timeout = min(
                        float(self.selection_config.get("selection_probe_timeout_seconds", 5)),
                        remaining,
                    )
                    self.check(attempts=1, probe_timeout=target_timeout)
                    self.log("node_selection", "selected", reason=reason,
                             node=item["node"], delay_ms=delay,
                             selection_chain=item["path"], target_probe="https_tls_ok",
                             controller_source=endpoint.source)
                    self._kick_mail_queue(force=reason == "confirmed_codex_transport_failure")
                    return True
                except Exception as exc:
                    self.log("node_candidate_test", "target_failed", reason=reason,
                             node=item["node"], delay_ms=delay,
                             selection_chain=item["path"],
                             error=f"{type(exc).__name__}: {exc}",
                             test="proxy_target_https_tls")
            self.log("node_selection", "all_candidates_failed", reason=reason,
                     tested=len(ordered), candidate_count=len(candidates))
            return False

    @staticmethod
    def _kick_mail_queue(*, force=False):
        try:
            import mail_notice
            mail_notice.kick(force=force)
        except Exception:
            # The notification path is deliberately independent of proxy health.
            pass

    def recover_network_fault(self, stop_requested=None):
        return self.select_best_node(
            "confirmed_codex_transport_failure", stop_requested=stop_requested
        )

    def recover(self):
        if not self.enabled or not self.config["stop"]:
            return False
        with locked(self.mutex), self.leases.open("a") as users:
            try:
                fcntl.flock(users, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.log("release", "leased")
                return False
            active = self._live_lease_records()
            if active:
                self.log("release", "leased", active=len(active))
                return False
            if self.hold.exists() or not self.close_after:
                self.log("release", "kept_open")
                return False
            record = self._record()
            if not record:
                return False
            identity, busy = self.identity()
            if not self.same_identity(record.get("listener"), identity):
                self.owner.unlink(missing_ok=True)
                self.log("release", "identity_changed", current=identity)
                return False
            authorized = record.get("lifecycle_authorized", False)
            if self.mode == "shared":
                authorized = bool(record.get("started_by_agent"))
            if not authorized or record.get("signature") != self.signature:
                self.log("release", "not_authorized", busy=busy)
                return False
            # Identity is checked again immediately before the state-changing call.
            latest, _ = self.identity()
            if not self.same_identity(record["listener"], latest):
                self.owner.unlink(missing_ok=True)
                self.log("release", "identity_changed_before_stop", current=latest)
                return False
            if self.control("status"):
                self.log(
                    "shutdown_policy",
                    "managed_takeover",
                    active_tcp_connections=busy,
                    external_client_identity="not_reliably_attributable",
                )
                self.control("stop")
            deadline = time.monotonic() + self.config["startup_timeout"]
            while time.monotonic() < deadline:
                current, _ = self.identity()
                process = record["listener"].get("process")
                process_alive = bool(process and _proc_identity(process["pid"]) == process)
                if not self.listening() and not process_alive and not self.control("status"):
                    self.owner.unlink(missing_ok=True)
                    (self.directory / "last-shutdown.json").write_text(json.dumps({"time": time.time(), "identity": record["listener"]}))
                    self.log("release", "stopped", identity=record["listener"])
                    return True
                if current and not self.same_identity(record["listener"], current):
                    self.owner.unlink(missing_ok=True)
                    self.log("release", "replacement_detected", current=current)
                    return False
                time.sleep(0.1)
            self.log("release", "incomplete", identity=record["listener"])
            raise ProxyError("proxy quit returned but process, core, port or service remains")

    @contextmanager
    def acquire(self):
        if not self.enabled:
            yield os.environ.copy(), ()
            return
        env = clean_env()
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = self.config["url"]
        lease = self.leases.open("a")
        token = self.lease_directory / f"{os.getpid()}-{time.time_ns()}.json"
        self.active_token = token
        try:
            with locked(self.mutex):
                fcntl.flock(lease, fcntl.LOCK_SH)
                write_record = {"process": _proc_identity(os.getpid()), "created": time.time(),
                                "lease": token.name}
                token.write_text(json.dumps(write_record, sort_keys=True))
                proxy_started = self.start()
            if proxy_started:
                self.select_best_node("proxy_restarted")
            try:
                self.check()
            except NetworkError:
                if not self.select_best_node("current_probe_failed"):
                    raise
            self.log("lease", "acquired")
            yield env, (lease.fileno(),)
        finally:
            # Close our shared flock before trying to obtain the exclusive last-user lock.
            try:
                fcntl.flock(lease, fcntl.LOCK_UN)
            finally:
                lease.close()
                token.unlink(missing_ok=True)
                self.active_token = None
            self.log("lease", "released")
            self.recover()

    def status_snapshot(self):
        if not self.enabled:
            return {"enabled": False}
        identity, busy = self.identity()
        record = self._record()
        snapshot = {
            "enabled": True,
            "mode": self.mode,
            "listening": bool(identity),
            "busy": busy,
            "identity": identity,
            "claimed": bool(record and self.same_identity(record.get("listener"), identity)),
            "started_by_agent": bool(record and record.get("started_by_agent")),
            "lifecycle_authorized": bool(record and record.get("lifecycle_authorized")),
            "keep_on": self.hold.exists(),
        }
        from mihomo_control import (
            MihomoController,
            current_route,
            find_openai_route_roots,
            resolve_controller,
        )
        endpoint, detail = resolve_controller(
            {"controller": self.selection_config}, persist_secret=False
        )
        if endpoint is None:
            snapshot["controller"] = {"available": False, "address": None, "detail": detail}
            return snapshot
        try:
            controller = MihomoController(endpoint)
            proxies = controller.proxies()
            rules = controller.rules()
            try:
                connections = controller.connections()
            except Exception:
                connections = []
            roots, evidence = find_openai_route_roots(proxies, rules, connections)
            snapshot["controller"] = {
                "available": True,
                "address": endpoint.url,
                "source": endpoint.source,
                "route_groups": roots,
                "route_evidence": evidence,
                "current_route": current_route(proxies, roots),
            }
        except Exception as exc:
            snapshot["controller"] = {
                "available": False,
                "address": endpoint.url,
                "source": endpoint.source,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        return snapshot
