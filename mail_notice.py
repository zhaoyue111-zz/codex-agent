"""Persistent, non-blocking SMTP notification outbox.

The CLI deliberately bootstraps imports from this source directory so
``python -I /path/to/mail_notice.py`` is independent of the caller's cwd and
cannot import a same-named module from a research project.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.message import EmailMessage
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time

SOURCE_DIR = Path(__file__).resolve().parent
if str(SOURCE_DIR) not in sys.path:
    sys.path.insert(0, str(SOURCE_DIR))

import paths


MAX_BACKOFF_SECONDS = 3600
BASE_BACKOFF_SECONDS = 60
MAX_SEND_ATTEMPTS = 8
MAX_SEND_AGE_SECONDS = 24 * 60 * 60
MAX_DISPATCH_ATTEMPTS = 32
MAX_DISPATCH_SECONDS = 24 * 60 * 60
MAX_DISPATCH_BATCH = 4
MAX_DISPATCH_SLEEP_SECONDS = 60


def directory():
    return paths.STATE / "mail"


def _write_json(path: Path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".notice-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def address_resolution():
    checked = []
    values = []
    for path in paths.mail_to_candidates():
        checked.append(str(path))
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            values.append((path, value))
    if not values:
        return {"address": None, "source": None, "checked_paths": checked, "conflict": False}
    chosen_path, chosen = values[0]
    distinct = {value for _path, value in values}
    return {
        "address": chosen,
        "source": str(chosen_path),
        "checked_paths": checked,
        "conflict": len(distinct) > 1,
        "conflict_paths": [str(path) for path, _value in values] if len(distinct) > 1 else [],
    }


def address():
    return address_resolution()["address"]


def _interpreter_supports_keyring(python):
    try:
        result = subprocess.run(
            [str(python), "-I", "-c",
             'import gi; gi.require_version("Secret", "1"); from gi.repository import Secret'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=5, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def mail_runtime_python():
    """Choose the dedicated interpreter used by every mail credential path."""
    configured = os.environ.get("CODEX_AGENT_MAIL_PYTHON")
    config_file = paths.CONFIG / "mail-python"
    if configured:
        preferred = configured.strip()
    else:
        try:
            preferred = config_file.read_text(encoding="utf-8").strip()
        except OSError:
            preferred = ""
    candidates = [preferred, sys.executable, "/usr/bin/python3"]
    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        try:
            resolved = str(Path(candidate).expanduser().resolve(strict=True))
        except OSError:
            continue
        if resolved in seen or not os.access(resolved, os.X_OK):
            continue
        seen.add(resolved)
        if _interpreter_supports_keyring(resolved):
            return resolved
    return str(Path(sys.executable).resolve())


def _credential_status_local():
    try:
        return "present" if keyring() else "missing"
    except Exception as exc:
        if isinstance(exc, ModuleNotFoundError) and exc.name:
            return f"unavailable:{type(exc).__name__}:{exc.name}"
        return f"unavailable:{type(exc).__name__}"


def credential_status_snapshot():
    """Return a keyring lookup result without returning the credential itself."""
    return {"credential_status": _credential_status_local(),
            "python": str(Path(sys.executable).resolve())}


def _credential_status():
    selected = mail_runtime_python()
    if Path(selected).resolve() == Path(sys.executable).resolve():
        return _credential_status_local(), selected
    try:
        result = subprocess.run(
            [selected, "-I", str(Path(__file__).resolve()), "credential-status"],
            cwd=str(SOURCE_DIR), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=8, check=False,
        )
        value = json.loads(result.stdout) if result.returncode == 0 else {}
        status = value.get("credential_status")
        if isinstance(status, str):
            return status, value.get("python", selected)
        error_type = "TimeoutExpired" if result.returncode < 0 else "HelperFailed"
        return f"unavailable:{error_type}", selected
    except subprocess.TimeoutExpired:
        return "unavailable:TimeoutExpired", selected
    except (OSError, ValueError, TypeError):
        return "unavailable:HelperFailed", selected


def keyring(save=False):
    mailbox = address()
    if not mailbox:
        raise LookupError("mail-to is not configured")
    import gi

    gi.require_version("Secret", "1")
    from gi.repository import Secret

    schema = Secret.Schema.new(
        "local.codex.lab.smtp",
        Secret.SchemaFlags.NONE,
        {"account": Secret.SchemaAttributeType.STRING},
    )
    attributes = {"account": mailbox}
    if save:
        existing = Secret.password_lookup_sync(schema, attributes, None)
        if existing:
            return existing
        if not sys.stdin.isatty():
            raise ValueError("interactive terminal required")
        password = getpass.getpass("请输入本机 QQ 邮箱 SMTP 授权码（不回显）：").strip()
        if not password or not Secret.password_store_sync(
            schema,
            attributes,
            Secret.COLLECTION_DEFAULT,
            "Codex Lab SMTP",
            password,
            None,
        ):
            raise ValueError("keyring unavailable")
        return password
    return Secret.password_lookup_sync(schema, attributes, None)


def summary(config, state, winner):
    reasons = {
        "target": "达到目标",
        "round_limit": "轮次用完",
        "repair_limit": "修复次数用完",
        "search_limit": "实验组数用完",
        "agent_stop": "模型结束任务",
        "auth": "登录失效",
        "network": "网络恢复次数用完",
        "proxy": "代理异常",
        "quota": "额度不足，等待恢复",
        "quota_timeout": "额度在恢复时间后 30 分钟内仍不可用",
        "model_killed": "模型被终止（原因详见本机日志）",
        "model_deadline": "模型调用达到期限",
        "external_sigkill": "模型进程收到外部 SIGKILL",
        "oom_killed": "模型进程被 OOM 终止",
        "interrupted": "用户停止",
        "external_signal": "模型进程收到外部信号",
        "program": "程序错误",
        "code_bug": "程序错误",
        "scheduler_fault_fused": "调度器恢复已熔断",
        "supervisor_budget_exhausted": "监督器恢复预算用完",
        "maintenance_failed": "维护修复失败",
        "maintenance_budget_exhausted": "维护预算用完",
        "low_disk": "磁盘空间不足",
        "config_error": "配置错误",
        "completion_incomplete": "任务交付项未完成",
        "invalid_response_exhausted": "模型回复校验重试用尽",
        "exception": "调度器异常",
        "scheduler_process_lost": "调度器进程失活",
        "scheduler_idle": "调度器长期无有效工作进程",
        "scheduler_orphan_worker": "调度器已退出，遗留工作进程仍运行",
        "supervisor_lost": "监督器进程失活",
        "scheduler_recovery": "调度器异常，正在尝试恢复",
        "scheduler_maintenance": "调度器异常，正在尝试维护修复",
        "supervisor_exception": "监督器异常",
        "scheduler_interrupted": "调度器被中断",
        "agent_configuration_error": "Codex 请求配置不兼容",
        "codex_incompatible": "Codex 版本或参数不兼容",
        "proxy_recovery_error": "代理恢复失败",
        "dispatch_io_error": "实验派发存储错误",
        "context_budget_insufficient": "上下文预算不足",
        "supervisor_unknown_phase": "未知调度阶段",
    }
    reason = state.get("reason", "")
    phase = state.get("phase", "failed")
    outcome = (
        "等待自动恢复" if phase == "waiting" else
        "异常，需要关注" if phase == "alert" else
        "成功"
        if reason == "target"
        else (
            "结束，未达标"
            if phase == "done" and reason not in ("repair_limit", "quota_timeout")
            else "失败"
        )
    )
    cause = ("网络异常，等待重试" if phase == "waiting" and reason == "network"
             else reasons.get(reason, "请查看本地日志"))
    name = Path(config.get("project", "unknown")).name.replace("\n", " ").replace("\r", " ")[:72]
    lines = [
        f"{name}：{outcome}，{cause}。第 {state.get('round', 0)} 轮，共 {state.get('searches', 0)} 组。"
    ]
    retry_at = state.get("retry_at")
    if phase == "waiting":
        if isinstance(retry_at, (float, int)) and retry_at > 0:
            try:
                resume_time = datetime.fromtimestamp(retry_at).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            except (OverflowError, OSError, ValueError):
                resume_time = "暂未确定"
        else:
            resume_time = "暂未确定"
        lines.append("预计下次重试：" + resume_time)
    if winner:
        metric = config.get("metric", "metric")
        value = (winner.get("validation") or {}).get(metric)
        if isinstance(value, (int, float)):
            lines.append(f"最佳验证 {metric}={value:.4f}，目标 {config.get('target')}。")
    history = state.get("history", [])
    if history:
        errors = {
            reasons.get(job.get("error"), "运行错误")
            for job in history[-1]
            if isinstance(job, dict) and "error" in job
        }
        if errors:
            lines.append("末轮异常：" + "、".join(sorted(errors)) + "。")
    detail = state.get("pause_detail")
    if detail:
        lines.append("本地诊断：" + str(detail).replace("\n", " ")[:500])
    return {"subject": f"[Codex Lab] {name} {outcome}", "body": "\n".join(lines)}


def _event_id(root, state, event_type):
    identity = {
        "root": str(Path(root).resolve()),
        "phase": state.get("phase"),
        "reason": state.get("reason"),
        "round": state.get("round", 0),
        "searches": state.get("searches", 0),
        "folders": state.get("folders", []),
        "fingerprint": (state.get("scheduler_fault") or {}).get("fingerprint"),
    }
    # The same terminal state observed by scheduler and supervisor is one event.
    # A later explicit resume constitutes a new episode. Older persisted notices
    # retain their original identity when no cycle was assigned.
    if state.get("notification_cycle"):
        identity["cycle"] = state["notification_cycle"]
    if state.get("phase") in ("waiting", "alert"):
        identity["episode"] = state.get("notice_episode", state.get("retry_at"))
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def enqueue(root, config, state, winner=None, *, event_type="terminal"):
    mailbox = directory()
    mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(mailbox, 0o700)
    resolution = address_resolution()
    notice = summary(config, state, winner)
    notice.update(
        id=_event_id(root, state, event_type),
        event_type=event_type,
        phase=state.get("phase"),
        reason=state.get("reason"),
        root=str(Path(root).resolve()),
        to=resolution["address"],
        recipient_source=resolution["source"],
        checked_paths=resolution["checked_paths"],
        recipient_conflict=resolution["conflict"],
        status="queued" if resolution["address"] else "notification_not_configured",
        status_reason="awaiting_smtp_attempt" if resolution["address"] else "recipient_not_configured",
        attempts=0,
        next_attempt_at=time.time() if resolution["address"] else None,
        created_epoch=time.time(),
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    path = mailbox / (notice["id"] + ".json")
    # Multiple observers may report the same state concurrently. Serialize
    # creation separately from the SMTP worker lock; never replace sent state.
    with (mailbox / "enqueue.lock").open("a") as lock:
        os.chmod(mailbox / "enqueue.lock", 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            _write_json(path, notice)
    return path


def notify_terminal(root, config, state, winner=None, *, event_type="terminal"):
    try:
        path = enqueue(root, config, state, winner, event_type=event_type)
        # A periodic watchdog can reconcile an already accepted terminal event
        # without spawning a useless dispatcher or resending the message.
        current = json.loads(path.read_text(encoding="utf-8"))
        if current.get("status") not in ("smtp_accepted", "retry_exhausted"):
            kick()
        return path
    except Exception as exc:
        try:
            directory().mkdir(mode=0o700, parents=True, exist_ok=True)
            with (directory() / "dispatcher.log").open("a", encoding="utf-8") as stream:
                print(datetime.now(timezone.utc).isoformat(), "enqueue_error", type(exc).__name__, file=stream)
        except OSError:
            pass
        return None


def _created_epoch(notice):
    value = notice.get("created_epoch")
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(notice["created_at"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, TypeError, ValueError):
        return time.time()


def _reschedule(notice, status, error_type, now, error_detail=None):
    notice["attempts"] = int(notice.get("attempts", 0)) + 1
    age = max(0, now - _created_epoch(notice))
    reason = error_detail or error_type
    notice.update(
        last_error=error_type,
        last_error_reason=reason,
        status_reason=reason,
        last_attempt_at=now,
    )
    if notice["attempts"] >= MAX_SEND_ATTEMPTS or age >= MAX_SEND_AGE_SECONDS:
        notice.update(status="retry_exhausted", exhaustion_reason="send_limit",
                      status_reason="retry_limit_exhausted: " + reason,
                      exhausted_at=now, next_attempt_at=None)
    else:
        delay = min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** min(10, notice["attempts"] - 1)))
        notice.update(status=status, next_attempt_at=now + delay)


def flush(password=None, *, force=False, max_attempts=None, deadline=None):
    mailbox = directory()
    mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(mailbox, 0o700)
    resolution = address_resolution()
    accepted = failed = waiting = unconfigured = exhausted = attempted = 0
    with (mailbox / "lock").open("a") as lock:
        os.chmod(mailbox / "lock", 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in sorted(mailbox.glob("*.json")):
            try:
                notice = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (path.with_suffix(".sent")).exists() or notice.get("status") == "smtp_accepted":
                continue
            if int(notice.get("attempts", 0)) >= MAX_SEND_ATTEMPTS:
                notice.update(status="retry_exhausted", exhaustion_reason="attempt_limit",
                              status_reason="retry_limit_exhausted: attempt_limit",
                              exhausted_at=time.time(), next_attempt_at=None)
                _write_json(path, notice)
                exhausted += 1
                continue
            if time.time() - _created_epoch(notice) >= MAX_SEND_AGE_SECONDS:
                notice.update(status="retry_exhausted", exhaustion_reason="age_limit",
                              status_reason="retry_limit_exhausted: age_limit",
                              exhausted_at=time.time(), next_attempt_at=None)
                _write_json(path, notice)
                exhausted += 1
                continue
            if not resolution["address"]:
                notice.update(
                    status="notification_not_configured",
                    status_reason="recipient_not_configured",
                    to=None,
                    recipient_source=None,
                    checked_paths=resolution["checked_paths"],
                    next_attempt_at=None,
                )
                _write_json(path, notice)
                unconfigured += 1
                continue
            now = time.time()
            if (not force and isinstance(notice.get("next_attempt_at"), (int, float))
                    and notice["next_attempt_at"] > now):
                waiting += 1
                continue
            if (max_attempts is not None and attempted >= max_attempts) or (
                deadline is not None and time.monotonic() >= deadline
            ):
                waiting += 1
                continue
            notice["to"] = resolution["address"]
            notice["recipient_source"] = resolution["source"]
            notice["checked_paths"] = resolution["checked_paths"]
            notice["recipient_conflict"] = resolution["conflict"]
            attempted += 1
            try:
                credential = password if password is not None else keyring()
            except Exception as exc:
                credential = None
                credential_error = type(exc).__name__
            else:
                credential_error = "keyring_secret_unavailable" if not credential else None
            if not credential:
                _reschedule(notice, "retry_wait", credential_error, now)
                exhausted += notice.get("status") == "retry_exhausted"
                _write_json(path, notice)
                failed += 1
                continue
            message = EmailMessage()
            message["From"] = message["To"] = notice["to"]
            message["Subject"] = notice["subject"]
            message["Message-ID"] = f"<{notice['id']}@codex-lab.local>"
            message.set_content(notice["body"])
            try:
                with smtplib.SMTP_SSL(
                    "smtp.qq.com", 465, timeout=12, context=ssl.create_default_context()
                ) as smtp:
                    smtp.login(notice["to"], credential)
                    refused = smtp.send_message(message)
                    if refused:
                        raise smtplib.SMTPRecipientsRefused(refused)
            except Exception as exc:
                detail = " ".join(str(exc).split())[:500]
                _reschedule(notice, "send_failed", type(exc).__name__, now, detail)
                exhausted += notice.get("status") == "retry_exhausted"
                _write_json(path, notice)
                failed += 1
            else:
                notice["attempts"] = int(notice.get("attempts", 0)) + 1
                notice.update(
                    status="smtp_accepted",
                    status_reason="smtp_server_accepted_message",
                    smtp_accepted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    next_attempt_at=None,
                    last_error=None,
                    last_error_reason=None,
                )
                _write_json(path, notice)
                accepted += 1
    return {"smtp_accepted": accepted, "send_failed": failed,
            "retry_wait": waiting, "notification_not_configured": unconfigured,
            "retry_exhausted": exhausted, "attempted": attempted}


def _dispatcher_lock_path():
    return directory() / "dispatcher.lock"


def dispatcher_running():
    path = _dispatcher_lock_path()
    if not path.exists():
        return False
    try:
        with path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def _pending_retry_deadline():
    eligible = []
    for path in directory().glob("*.json"):
        try:
            notice = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if notice.get("status") not in ("queued", "retry_wait", "send_failed"):
            continue
        value = notice.get("next_attempt_at")
        eligible.append(value if isinstance(value, (int, float)) else time.time())
    return min(eligible) if eligible else None


def dispatch_worker(lock_fd, *, force=False):
    """Drain durable notices until empty, unavailable, or a hard work bound."""
    os.fstat(lock_fd)  # The inherited descriptor owns the singleton flock.
    started = time.monotonic()
    total_attempts = 0
    force_next = bool(force)
    while time.monotonic() - started < MAX_DISPATCH_SECONDS and total_attempts < MAX_DISPATCH_ATTEMPTS:
        remaining = MAX_DISPATCH_ATTEMPTS - total_attempts
        result = flush(
            force=force_next,
            max_attempts=min(MAX_DISPATCH_BATCH, remaining),
            deadline=started + MAX_DISPATCH_SECONDS,
        )
        force_next = False
        total_attempts += result["attempted"]
        due = _pending_retry_deadline()
        if due is None:
            return 0
        remaining_time = MAX_DISPATCH_SECONDS - (time.monotonic() - started)
        if remaining_time <= 0 or total_attempts >= MAX_DISPATCH_ATTEMPTS:
            break
        wait_seconds = min(MAX_DISPATCH_SLEEP_SECONDS, max(0, due - time.time()), remaining_time)
        if wait_seconds:
            time.sleep(wait_seconds)
    if _pending_retry_deadline() is None:
        return 0
    _dispatch_log("dispatch_bound_reached", attempts=total_attempts)
    return 0


def _dispatch_log(event, **details):
    mailbox = directory()
    mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(mailbox, 0o700)
    try:
        with (mailbox / "dispatcher.log").open("a", encoding="utf-8") as stream:
            print(datetime.now(timezone.utc).isoformat(), event,
                  json.dumps(details, sort_keys=True), file=stream)
    except OSError:
        pass


def kick(*, force=False):
    """Start one detached bounded outbox worker; SMTP never runs on the scheduler stack."""
    if os.environ.get("CODEX_AGENT_MAIL_DISABLE_DISPATCH") == "1":
        return None
    mailbox = directory()
    try:
        mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(mailbox, 0o700)
        lock = _dispatcher_lock_path().open("a")
        os.chmod(_dispatcher_lock_path(), 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return None
        output = (mailbox / "dispatcher.log").open("a", encoding="utf-8")
        os.chmod(mailbox / "dispatcher.log", 0o600)
        python = mail_runtime_python()
        command = [python, "-I", str(Path(__file__).resolve()),
                   "dispatch", str(lock.fileno())]
        if force:
            command.append("--force")
        try:
            process = subprocess.Popen(
                command,
                cwd=str(SOURCE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                start_new_session=True,
                close_fds=True,
                pass_fds=(lock.fileno(),),
            )
            return process.pid
        finally:
            output.close()
            lock.close()
    except Exception as exc:
        try:
            with (mailbox / "dispatcher.log").open("a", encoding="utf-8") as stream:
                print(datetime.now(timezone.utc).isoformat(), "dispatch_start_failed", type(exc).__name__, file=stream)
        except OSError:
            pass
        return None


def status_snapshot(*, check_keyring=False):
    resolution = address_resolution()
    counts = {}
    pending = []
    mailbox = directory()
    try:
        notices = list(mailbox.glob("*.json"))
    except OSError:
        notices = []
    for path in notices:
        try:
            notice = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            counts["invalid"] = counts.get("invalid", 0) + 1
            continue
        status = notice.get("status", "queued")
        counts[status] = counts.get(status, 0) + 1
        pending.append({
            "id": notice.get("id", path.stem),
            "status": status,
            "reason": notice.get("reason"),
            "phase": notice.get("phase"),
            "event_type": notice.get("event_type"),
            "created_at": notice.get("created_at"),
            "attempts": notice.get("attempts", 0),
            "next_attempt_at": notice.get("next_attempt_at"),
            "last_error": notice.get("last_error"),
            "last_error_reason": notice.get("last_error_reason"),
            "status_reason": notice.get("status_reason"),
        })
    credential = "not_checked"
    credential_python = mail_runtime_python()
    if check_keyring:
        if not resolution["address"]:
            credential = "no_recipient"
        else:
            credential, credential_python = _credential_status()
    return {
        "recipient_configured": bool(resolution["address"]),
        "recipient_source": resolution["source"],
        "checked_paths": resolution["checked_paths"],
        "recipient_conflict": resolution["conflict"],
        "recipient_priority": "current config directory, then legacy source private-config",
        "credential_status": credential,
        "credential_python": credential_python,
        "dispatcher_python": mail_runtime_python(),
        "dispatcher_running": dispatcher_running(),
        "outbox_directory": str(mailbox),
        "counts": counts,
        "pending": pending,
    }


def summary_for_status():
    return status_snapshot(check_keyring=True)


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] not in ("setup", "flush", "status", "dispatch", "credential-status"):
        raise SystemExit("usage: mail_notice.py setup|flush [--force]|status [--check-keyring]|dispatch LOCK_FD [--force]")
    action = arguments[0]
    force = "--force" in arguments[1:]
    try:
        if action == "dispatch":
            return dispatch_worker(int(arguments[1]), force=force)
        if action == "credential-status":
            print(json.dumps(credential_status_snapshot(), ensure_ascii=False))
            return 0
        if action == "status":
            print(json.dumps(status_snapshot(check_keyring="--check-keyring" in arguments[1:]),
                             ensure_ascii=False, indent=2))
            return 0
        if action == "flush" and not address():
            result = flush(None, force=force)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        password = keyring(save=action == "setup")
        if not password:
            result = flush(None, force=force)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if action == "setup":
            with smtplib.SMTP_SSL(
                "smtp.qq.com", 465, timeout=12, context=ssl.create_default_context()
            ) as server:
                server.login(address(), password)
            print("SMTP 登录验证通过")
        result = flush(password, force=force or action == "setup")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        # Never include exception text from an authentication provider or SMTP.
        print("mail operation failed:", type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.environ.setdefault(
        "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus"
    )
    raise SystemExit(main())
