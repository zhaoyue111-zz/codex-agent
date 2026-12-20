"""Independent, bounded scheduler process supervisor.

The supervisor deliberately performs reconciliation and process checks outside
the scheduler loop. It never kills a worker and will not restart a stopped run.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import lab
import mail_notice
import paths


def _read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _append(path, item):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as stream:
        stream.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _active_worker(root, state):
    """A held per-call lock is the authoritative worker identity check."""
    for folder_name in state.get("folders", []):
        folder = Path(folder_name)
        lock_path = folder / "lock"
        if not lock_path.exists():
            continue
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            finally:
                try:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                except OSError:
                    pass
        for name in ("worker.pid.json", "train.pid.json", "evaluate.pid.json", "pid.json"):
            pid_file = folder / name
            if not pid_file.is_file():
                continue
            value = _read(pid_file)
            pid = value.get("pid") if isinstance(value, dict) else value
            if type(pid) is not int or pid <= 0:
                continue
            proc = Path(f"/proc/{pid}")
            if not proc.exists():
                continue
            try:
                stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
                if stat[0] == "Z":
                    continue
                command = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except (OSError, IndexError):
                # If identity cannot be read, defer recovery instead of risking
                # a duplicate process on the same GPU or model session.
                return True
            if name == "worker.pid.json":
                expected = "_worker"
            elif name in ("train.pid.json", "evaluate.pid.json"):
                expected = "offline.py"
            else:
                metadata = _read(folder / "call-metadata.json", {}) or {}
                arguments = metadata.get("arguments", [])
                expected = Path(arguments[0]).name if arguments else "codex"
            if expected and expected in command:
                return True
    return False


def _fingerprint(state):
    fault = state.get("scheduler_fault") or {}
    value = "\0".join((
        str(fault.get("exception_type", "unknown")),
        str(fault.get("message", "")),
        str(fault.get("phase", state.get("phase"))),
        str(state.get("round", 0)),
    ))
    return hashlib.sha256(value.encode()).hexdigest()


def _pause(root, state, reason, detail):
    state.update(phase="paused", reason=reason, pause_detail=detail)
    state.pop("recovery_phase", None)
    lab.write(paths.internal_path(root, "state.json"), state)
    lab.log_event(root, f"supervisor paused: {reason}: {detail}")
    try:
        config = _read(paths.internal_path(root, "config.json"), {}) or {}
        mail_notice.notify_terminal(
            root, config, state, event_type="supervisor_pause"
        )
        resolution = mail_notice.address_resolution()
        lab.log_event(
            root,
            "notification event=supervisor_pause status="
            + ("queued" if resolution.get("address") else "notification_not_configured")
            + " recipient_source=" + (resolution.get("source") or "none"),
        )
    except Exception as exc:
        lab.log_event(root, f"notification enqueue error: {type(exc).__name__}")


def _fault_class(state, root):
    if paths.internal_path(root, "STOP").exists():
        return "user_stop"
    fault = state.get("scheduler_fault") or {}
    if not fault:
        return "scheduler_process_lost"
    message = (str(fault.get("message", "")) + " " + str(fault.get("traceback", ""))).lower()
    exception = fault.get("exception_type")
    if exception == "InterruptedError":
        return "user_stop"
    if exception == "PermissionError" or any(word in message for word in ("unauthorized", "authentication", "api key", "permission denied")):
        return "auth_or_permission"
    if "no space left" in message or "enospc" in message or fault.get("errno") == 28:
        return "disk_full"
    if exception == "FileNotFoundError" and any(word in message for word in ("dataset", "weight", "checkpoint", "/data/", "/mnt/")):
        return "missing_research_data"
    if any(word in message for word in ("quota", "usage limit", "rate limit", "429")):
        return "quota"
    if any(word in message for word in ("connection reset", "connection refused", "timed out", "network")):
        return "network"
    return "scheduler_code_defect"


def _maintenance(root, state, fingerprint, budget):
    fault = state.get("scheduler_fault") or {}
    fault = dict(fault, fingerprint=fingerprint)
    try:
        import maintenance
        result = maintenance.run_repair(root, fault)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result = {"status": "maintenance_failed", "error": f"{type(exc).__name__}: {exc}"}
    _append(paths.internal_path(root, "recovery.jsonl"), {
        "time": time.time(), "action": "maintenance_candidate", "fingerprint": fingerprint,
        "result": result,
    })
    if result.get("status") == "budget_exhausted":
        _pause(root, state, "maintenance_budget_exhausted", f"independent maintenance budget {budget} exhausted")
    elif result.get("status") not in ("candidate_ready", "validation_failed"):
        _pause(root, state, "maintenance_failed", json.dumps(result, ensure_ascii=False))
    return result


def _restart(root, config):
    lock_path = paths.internal_path(root, "scheduler.lock")
    lock = lock_path.open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return False
    project = Path(config["project"]).resolve()
    log = paths.internal_path(root, "scheduler.log").open("a")
    with paths.internal_path(root, "scheduler.stderr.log").open("a") as error_log:
        process = subprocess.Popen(
            [sys.executable, "-E", "-u", str(lab.HERE / "lab.py"), "_background", str(root), "resume", str(lock.fileno())],
            cwd=project,
            pass_fds=(lock.fileno(),),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=error_log,
        )
    log.close()
    lock.close()  # Child retains the shared flock open-file description.
    return process.pid


def _retry_deadline(state, config, category, now):
    """Reuse the scheduler's bounded quota and network backoff policy."""
    retry_at = state.get("retry_at")
    if isinstance(retry_at, (int, float)) and retry_at > now:
        return float(retry_at)
    if category == "network":
        proxy = config.get("proxy", {})
        retries = int(state.get("retries", 0)) + 1
        delay = min(
            int(proxy.get("retry_cap", 3600)),
            int(proxy.get("retry_seconds", 60)) * 2 ** min(10, retries - 1),
        )
        state["retries"] = retries
        return now + max(0, delay)
    if category == "quota":
        reset_at = now + int(config.get("quota_seconds", 18000))
        deadline = reset_at + int(config.get("quota_max_delay_seconds", 1800))
        state.setdefault("quota_deadline_at", deadline)
        return min(
            reset_at + int(config.get("quota_grace_seconds", 300)),
            state["quota_deadline_at"],
        )
    return now


def supervise(root, poll_seconds=1.0):
    root = Path(root).resolve()
    migration_guard_path = paths.internal_path(root, "migration.lock")
    migration_guard_path.parent.mkdir(parents=True, exist_ok=True)
    with migration_guard_path.open("a") as migration_guard:
        try:
            fcntl.flock(migration_guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            return _supervise_under_guard(root, poll_seconds)
        finally:
            fcntl.flock(migration_guard, fcntl.LOCK_UN)


def _supervise_under_guard(root, poll_seconds=1.0):
    root = Path(root).resolve()
    lock_path = paths.internal_path(root, "supervisor.lock")
    with lock_path.open("a") as own_lock:
        try:
            fcntl.flock(own_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        lab.write(paths.internal_path(root, "supervisor.pid.json"), os.getpid())
        state_file = paths.internal_path(root, "supervisor-state.json")
        ledger = _read(state_file, {"restart_count": 0, "fingerprints": []})
        while True:
            if paths.internal_path(root, "STOP").exists():
                return
            state = _read(paths.internal_path(root, "state.json"), {}) or {}
            if state.get("phase") in ("paused", "done"):
                return
            if lab.running(root):
                time.sleep(poll_seconds)
                continue
            if state.get("phase") not in ("ready", "waiting", "model", "batch", "scheduler_fault"):
                _pause(root, state, "supervisor_unknown_phase", str(state.get("phase")))
                return
            if _active_worker(root, state):
                time.sleep(poll_seconds)
                continue
            config = _read(paths.internal_path(root, "config.json"), {}) or {}
            budget = int(config.get("supervisor_restart_budget", 2))
            fingerprint = _fingerprint(state)
            category = _fault_class(state, root)
            if category in ("auth_or_permission", "disk_full", "missing_research_data", "user_stop"):
                detail = {
                    "auth_or_permission": "check Codex authentication and filesystem permissions, then resume",
                    "disk_full": "free disk space before resuming; no automatic cleanup was attempted",
                    "missing_research_data": "restore the configured local data or checkpoint path before resuming",
                    "user_stop": "user interruption was recorded; resume explicitly when ready",
                }[category]
                _append(paths.internal_path(root, "recovery.jsonl"), {
                    "time": time.time(), "action": "pause_nonrecoverable", "category": category,
                    "fingerprint": fingerprint, "phase": state.get("phase"), "detail": detail,
                })
                _pause(root, state, "scheduler_fault_" + category, detail)
                return
            fingerprints = ledger.setdefault("fingerprints", [])
            repetitions = sum(item == fingerprint for item in fingerprints)
            if repetitions:
                detail = f"重复故障指纹 {fingerprint[:16]}；自动重启熔断"
                _append(paths.internal_path(root, "recovery.jsonl"), {
                    "time": time.time(), "action": "fuse", "fingerprint": fingerprint,
                    "phase": state.get("phase"), "reason": detail,
                })
                if category == "scheduler_code_defect":
                    maintenance_budget = int(config.get("maintenance_repair_budget", 0))
                    if maintenance_budget:
                        _maintenance(root, state, fingerprint, maintenance_budget)
                    else:
                        _pause(root, state, "scheduler_fault_fused", detail)
                else:
                    _pause(root, state, "scheduler_fault_" + category, detail)
                return
            if category in ("network", "quota"):
                now = time.time()
                wait_until = ledger.get("wait_until") if ledger.get("wait_fingerprint") == fingerprint else None
                if not isinstance(wait_until, (int, float)):
                    wait_until = _retry_deadline(state, config, category, now)
                    if category == "quota" and state.get("quota_deadline_at"):
                        wait_until = min(wait_until, state["quota_deadline_at"])
                    ledger.update(wait_until=wait_until, wait_fingerprint=fingerprint, wait_category=category)
                    lab.write(state_file, ledger)
                    _append(paths.internal_path(root, "recovery.jsonl"), {
                        "time": now, "action": "wait", "category": category,
                        "until": wait_until, "fingerprint": fingerprint,
                    })
                    if category == "network":
                        state["retry_at"] = wait_until
                    else:
                        state["retry_at"] = wait_until
                    lab.write(paths.internal_path(root, "state.json"), state)
                if time.time() < wait_until:
                    if paths.internal_path(root, "STOP").exists():
                        return
                    time.sleep(min(max(0.01, poll_seconds), max(0.01, wait_until - time.time())))
                    continue
                if category == "quota" and state.get("quota_deadline_at", 0) <= time.time():
                    _pause(root, state, "quota_timeout", "quota recovery window expired; resume after checking account limits")
                    return
                ledger.pop("wait_until", None)
                ledger.pop("wait_fingerprint", None)
                ledger.pop("wait_category", None)
                lab.write(state_file, ledger)
            if ledger.get("restart_count", 0) >= budget:
                maintenance_budget = int(config.get("maintenance_repair_budget", 0))
                if category == "scheduler_code_defect" and maintenance_budget:
                    _maintenance(root, state, fingerprint, maintenance_budget)
                else:
                    _pause(root, state, "supervisor_budget_exhausted", f"scheduler restart budget {budget} exhausted ({category})")
                return
            if state.get("phase") == "scheduler_fault":
                recovery_phase = state.pop("recovery_phase", None)
                if recovery_phase not in ("ready", "waiting", "model", "batch"):
                    _pause(root, state, "scheduler_recovery_unsafe", f"unknown recovery phase {recovery_phase!r}")
                    return
                state["phase"] = recovery_phase
                state["reason"] = "scheduler_recovered"
                lab.write(paths.internal_path(root, "state.json"), state)
            fingerprints.append(fingerprint)
            ledger["restart_count"] = ledger.get("restart_count", 0) + 1
            ledger["last_restart_at"] = time.time()
            ledger["last_fingerprint"] = fingerprint
            lab.write(state_file, ledger)
            event = {
                "time": time.time(), "action": "restart", "fingerprint": fingerprint,
                "phase": state.get("phase"), "round": state.get("round"),
                "restart_count": ledger["restart_count"], "budget": budget,
                "cause": state.get("scheduler_fault", {}).get("exception_type", "scheduler exited unexpectedly"),
            }
            _append(paths.internal_path(root, "recovery.jsonl"), event)
            lab.log_event(root, f"supervisor restart {ledger['restart_count']}/{budget} phase={state.get('phase')}")
            pid = _restart(root, config)
            if not pid:
                time.sleep(poll_seconds)
                continue
            event["pid"] = pid
            _append(paths.internal_path(root, "recovery.jsonl"), dict(event, action="restart_started"))
            time.sleep(poll_seconds)


if __name__ == "__main__":
    supervise(Path(sys.argv[1]))
