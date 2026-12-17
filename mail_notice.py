import getpass
import hashlib
import json
import os
from pathlib import Path
import smtplib
import ssl
import sys
import tempfile
from email.message import EmailMessage


def directory():
    return Path.home() / ".local/state/codex-lab/mail"


def address():
    return (Path.home() / ".config/codex-lab/mail-to").read_text().strip()


def keyring(save=False):
    import gi

    gi.require_version("Secret", "1")
    from gi.repository import Secret

    schema = Secret.Schema.new(
        "local.codex.lab.smtp",
        Secret.SchemaFlags.NONE,
        {"account": Secret.SchemaAttributeType.STRING},
    )
    attributes = {"account": address()}
    if save:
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
    return Secret.password_lookup_sync(schema, attributes, None)


def summary(config, state, winner):
    reasons = {
        "target": "达到目标",
        "round_limit": "轮次用完",
        "repair_limit": "修复次数用完",
        "search_limit": "实验组数用完",
        "agent_stop": "模型结束任务",
        "auth": "登录失效",
        "network": "网络异常",
        "proxy": "代理异常",
        "quota": "额度不足",
        "quota_timeout": "额度在恢复时间后 30 分钟内仍不可用",
        "model_killed": "模型超时或被终止",
        "program": "程序错误",
        "interrupted": "进程中断",
        "cuda_oom": "显存不足",
        "low_disk": "磁盘空间不足",
        "config_error": "配置错误",
        "exception": "调度器异常",
    }
    reason = state.get("reason", "")
    outcome = (
        "成功"
        if reason == "target"
        else (
            "失败"
            if state["phase"] != "done"
            or not winner
            or reason in ("repair_limit", "quota_timeout")
            else "结束，未达标"
        )
    )
    cause = reasons.get(reason, "请查看本地日志")
    name = Path(config["project"]).name.replace("\n", " ").replace("\r", " ")[:72]
    lines = [
        f"{name}：{outcome}，{cause}。第 {state['round']} 轮，共 {state['searches']} 组。"
    ]
    if winner:
        metric = config["metric"]
        lines.append(
            f"最佳验证 {metric}={winner['validation'][metric]:.4f}，目标 {config['target']}。"
        )
    if state["history"]:
        errors = {
            reasons.get(job["error"], "运行错误")
            for job in state["history"][-1]
            if "error" in job
        }
        if errors:
            lines.append("末轮异常：" + "、".join(sorted(errors)) + "。")
    return {"subject": f"[Codex Lab] {name} {outcome}", "body": "\n".join(lines)}


def enqueue(root, config, state, winner):
    mailbox = directory()
    mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    notice = summary(config, state, winner)
    notice["to"] = address()
    payload = json.dumps(notice, ensure_ascii=False)
    key = hashlib.sha256((str(root) + payload).encode()).hexdigest()
    path = mailbox / (key + ".json")
    if not path.with_suffix(".sent").exists():
        with tempfile.NamedTemporaryFile(mode="w", dir=mailbox, delete=False) as temp:
            temp.write(payload)
        os.replace(temp.name, path)
    return path


def flush(password):
    import fcntl

    mailbox = directory()
    mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (mailbox / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in sorted(mailbox.glob("*.json")):
            notice = json.loads(path.read_text())
            if notice["to"] != address() or path.with_suffix(".sent").exists():
                continue
            message = EmailMessage()
            message["From"] = message["To"] = notice["to"]
            message["Subject"] = notice["subject"]
            message["Message-ID"] = f"<{path.stem}@codex-lab.local>"
            message.set_content(notice["body"])
            with smtplib.SMTP_SSL(
                "smtp.qq.com", 465, timeout=12, context=ssl.create_default_context()
            ) as smtp:
                smtp.login(address(), password)
                smtp.send_message(message)
                path.rename(path.with_suffix(".sent"))
            print("SMTP 已接受通知")


if __name__ == "__main__":
    os.environ.setdefault(
        "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus"
    )
    try:
        password = keyring(sys.argv[1] == "setup")
        if not password:
            sys.exit("未设置 SMTP 授权码，邮件保留待发；请运行 codex-agent mail-setup")
        if sys.argv[1] == "setup":
            with smtplib.SMTP_SSL(
                "smtp.qq.com", 465, timeout=12, context=ssl.create_default_context()
            ) as server:
                server.login(address(), password)
            print("SMTP 登录验证通过")
        flush(password)
    except Exception as exc:
        sys.exit(
            "发信或密钥环错误：" + type(exc).__name__ + "；请检查 SMTP 授权码及网络。"
        )
