import paths
import argparse
import fcntl
import hashlib
import os
import shutil
from pathlib import Path
import subprocess
import sys
import time
import uuid
import json

import lab
import analysis_engine
import research
import storage as storage_tools
import eventlog
import migration
import doctor as doctor_tools
from proxy_manager import ProxyError, ProxyManager, locked

STORE = paths.PROJECTS
CONFIG = paths.CONFIG / "config.yaml"


def location(project):
    new = paths.preview_project(project)
    if new.exists():
        return new
    legacy = paths.legacy_project(project)
    if (legacy / "current.json").is_file():
        return legacy
    return new


def proxy_command(action):
    import yaml

    path = paths.config_file()
    config = yaml.safe_load(path.read_text()).get("proxy", {})
    manager = ProxyManager(config)
    if not manager.enabled:
        raise ValueError("代理管理未启用")
    if action == "keep-on":
        manager.hold.touch()
        with locked(manager.mutex):
            manager.start()
        print(f"代理保持开启：{config['url']}；执行 codex-agent proxy auto 恢复自动关闭")
    elif action == "auto":
        manager.hold.unlink(missing_ok=True)
        print("代理恢复自动管理；将在下一次模型阶段结束且无 Agent 租约时关闭")
    else:
        mode = "人工保持开启" if manager.hold.exists() else "自动管理"
        snapshot = manager.status_snapshot()
        print(mode + "；代理状态：" + json.dumps(snapshot, ensure_ascii=False, indent=2))


def current(directory):
    if (directory / "project.json").is_file():
        return paths.get_current(directory)
    pointer = directory / "current.json"
    if pointer.exists():
        return directory / lab.read(pointer)
    return None


def apply_reload(root):
    if lab.read(paths.internal_path(root, "state.json"))["phase"] not in ("ready", "waiting", "paused"):
        raise ValueError("未到安全边界，不修改配置。请用普通 resume 接回原任务")
    lab.reload_config(root, lab.read(paths.internal_path(root, "config.json")), force=True)


def queue_resume(root, project, log):
    pending = paths.internal_path(root, "pending-resume.json")
    if pending.exists():
        raise ValueError("已登记自动恢复；再次 stop 可以取消")
    lab.updated_config(lab.read(paths.internal_path(root, "config.json")), force=True)
    token = uuid.uuid4().hex
    with paths.internal_path(root, "scheduler.stderr.log").open("a") as error_log:
        process = subprocess.Popen(
            [sys.executable, "-E", "-u", __file__, "_after_stop", str(root), token],
            cwd=project,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=error_log,
        )
    lab.write(pending, {"token": token, "pid": process.pid})
    lab.log_event(root, f"queued reload after stop PID={process.pid}")
    print(f"已登记安全停止后重载并恢复 PID={process.pid}，再次 stop 可取消")


def after_stop(root, token):
    pending = paths.internal_path(root, "pending-resume.json")
    with (paths.internal_path(root, "scheduler.lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with locked(root.parents[2] / "project.lock" if root.parent.parent.name == "tasks" else root.parent / "project.lock"):
            if not pending.exists() or lab.read(pending)["token"] != token:
                return
            pending.unlink()
            project_data = root.parents[2] if root.parent.parent.name == "tasks" else root.parent
            if current(project_data) != root or not paths.internal_path(root, "STOP").exists():
                return
            apply_reload(root)
            (paths.internal_path(root, "STOP")).unlink()
            lab.log_event(root, "resuming after safe stop")
        lab.run(root, True, os.dup(lock.fileno()))


def background(root, project, action, conda=None, reload_config=False):
    with (paths.internal_path(root, "scheduler.lock")).open("a") as lock, (paths.internal_path(root, "scheduler.log")).open(
        "a"
    ) as log:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if reload_config and (paths.internal_path(root, "STOP")).exists():
                return queue_resume(root, project, log)
            raise ValueError("调度器正在运行，请用 codex-agent status 查看") from None
        if action == "resume":
            if reload_config:
                apply_reload(root)
            (paths.internal_path(root, "pending-resume.json")).unlink(missing_ok=True)
            if conda:
                state = lab.read(paths.internal_path(root, "state.json"))
                if state["phase"] not in ("ready", "paused", "waiting"):
                    raise ValueError(
                        "当前阶段可能仍有工作进程，不能切换环境；请先正常恢复并在安全边界停止"
                    )
                config = lab.read(paths.internal_path(root, "config.json"))
                old = config.get("conda_env") or sys.executable
                lab.set_conda(config, conda)
                backup = paths.internal_dir(root, create=True) / ("config-before-conda-" + uuid.uuid4().hex + ".json")
                lab.write(backup, lab.read(paths.internal_path(root, "config.json")))
                lab.write(paths.internal_path(root, "config.json"), config)
                lab.log_event(root, f"conda: {old} -> {conda}; backup={backup.name}")
            (paths.internal_path(root, "STOP")).unlink(missing_ok=True)
        lab.log_event(root, f"{action} project={project}")
        with paths.internal_path(root, "scheduler.stderr.log").open("a") as error_log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-E",
                    "-u",
                    str(lab.HERE / "lab.py"),
                    "_background",
                    str(root),
                    action,
                    str(lock.fileno()),
                ],
                cwd=project,
                pass_fds=(lock.fileno(),),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=error_log,
            )
        supervisor_log_path = paths.internal_path(root, "supervisor.log")
        supervisor_log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with supervisor_log_path.open("a") as supervisor_log:
            with paths.internal_path(root, "supervisor.stderr.log").open("a") as supervisor_error:
                supervisor = subprocess.Popen(
                    [sys.executable, "-E", "-u", str(lab.HERE / "supervisor.py"), str(root)],
                    cwd=project,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=supervisor_log,
                    stderr=supervisor_error,
                )
        lab.write(paths.internal_path(root, "supervisor.pid.json"), supervisor.pid)
        print(f"后台调度器 PID={process.pid}\n项目：{project}\n运行目录：{root}")


def start(args, project, directory, previous):
    if previous and (
        lab.read(previous / "state.json")["phase"] != "done" or lab.running(previous)
    ):
        raise ValueError(
            "已有未结束任务，请用 codex-agent status 查看，或 codex-agent resume 恢复"
        )
    task = project / args.task
    if not task.is_file():
        raise ValueError(f"找不到任务文件 {task}，可先运行 codex-agent init")
    if not task.read_text().strip():
        raise ValueError(f"任务文件为空：{task}")
    config = args.config or paths.config_file()
    options = project / "codex-agent.yaml"
    task_slug = Path(args.task).stem
    if not args.config and options.is_file():
        import yaml

        configured = yaml.safe_load(options.read_text()) or {}
        task_slug = configured.get("task_slug", task_slug)
    directory = paths.resolve_project(project)
    root = paths.task_run_path(directory, task_slug)
    lab.initialize(
        root,
        config.resolve(),
        project,
        task,
        options if not args.config and options.is_file() else None,
    )
    paths.set_current(directory, root, task_slug)
    background(root, project, "start")


def summary(root):
    state = lab.read(paths.internal_path(root, "state.json"))
    running = lab.running(root)
    if state["phase"] == "done":
        label = "已结束"
    elif (paths.internal_path(root, "STOP")).exists():
        label = "正在安全停止" if running else "已停止"
        if (paths.internal_path(root, "pending-resume.json")).exists():
            label += "（已登记重载并恢复）"
    else:
        label = "运行中" if running else "调度器未运行"
    return f"{label} phase={state['phase']} round={state['round']} {state.get('reason','')}"


def live(pid):
    return bool(pid and Path(f"/proc/{pid}").exists())


def status(root):
    state = lab.status(root)
    config = lab.read(paths.internal_path(root, "config.json"))
    print(
        f"项目：{config.get('project_slug', Path(config['project']).name)} ({config['project']})"
        f"\n任务：{config.get('task_slug', 'legacy')}\n运行目录：{root}\n{summary(root)}"
    )
    print(f"实际存储：{root.resolve()}")
    print(f"当前任务占用：{storage_tools.tree_bytes(root)} bytes")
    free = shutil.disk_usage(root).free / 1024**3
    print(f"运行盘可用：{free:.2f} GiB（保护阈值 {config.get('min_free_gib', 0)} GiB）")
    if state["phase"] == "paused":
        detail = state.get("pause_detail")
        if (
            not detail
            and state.get("reason") == "config_error"
            and (paths.internal_path(root, "scheduler.log")).is_file()
        ):
            for line in reversed(lab.tail(paths.internal_path(root, "scheduler.log")).splitlines()):
                if "config error: " in line:
                    detail = line.partition("config error: ")[2]
                    break
        print("暂停原因：", detail or state.get("reason", "详见 scheduler.log"))
    print("训练环境：", config.get("conda_env") or sys.executable)
    print(
        "自动重载：",
        bool(config.get("auto_reload")),
        "总预算（轮次/组数/修复）：",
        config["max_rounds"],
        config["max_searches"],
        config["max_repairs"],
    )
    print(
        "主模型：",
        config.get("model", "继承 CLI"),
        "修复回退：",
        config.get("fallback_model", "未配置"),
        f"（失败修复 {config.get('fallback_after_repairs', 1)} 次后）",
        "推理强度：",
        config.get("reasoning_effort", "继承 CLI"),
        "Session轮换：",
        f"每 {config.get('session_rollover_rounds', 0)} 轮"
        if config.get("session_rollover_rounds")
        else "关闭",
    )
    mail = lab.mail_notice.status_snapshot()
    print(
        "邮件通知：",
        "收件地址已配置" if mail["recipient_configured"] else "notification_not_configured",
        "来源：" + (mail["recipient_source"] or "none"),
        "队列：" + json.dumps(mail["counts"], ensure_ascii=False),
    )
    if state.get("retry_at"):
        print("下次允许重试：", time.ctime(state["retry_at"]))
    if state.get("quota_deadline_at"):
        print("额度恢复最晚等待：", time.ctime(state["quota_deadline_at"]))
    active_codex = False
    for folder, worker in state["workers"].items():
        if "done.json" in worker:
            continue
        if state["phase"] == "model" and live(worker.get("pid.json")):
            active_codex = True
        if "job.json" in worker:
            stage = "evaluate" if "evaluate.pid.json" in worker else "train"
            pid = worker.get(stage + ".pid.json")
            job = worker["job.json"]
            process_running = live(pid)
            process_label = "运行中" if process_running else "阶段切换中"
            stage_next = "独立评估" if stage == "train" else "回交模型"
            print(
                f"进度：实验={job.get('experiment_id', Path(folder).name)} "
                f"GPU={job['gpu']} 阶段={stage} 进程={process_label} "
                f"PID={pid if process_running else '-'}"
            )
            output_dir = Path(job.get("output_directory", folder))
            progress = None
            total_steps = None
            best_dice = None
            for candidate in (output_dir / "progress.json", output_dir / "analysis.json"):
                try:
                    value = lab.read(candidate)
                except (OSError, ValueError):
                    continue
                if not isinstance(value, dict):
                    continue
                if candidate.name == "progress.json":
                    progress = value.get("iteration", value.get("step", value.get("epoch")))
                    total_steps = value.get("total_steps", value.get("max_steps", value.get("training_budget")))
                    best_dice = value.get("best_validation_dice", value.get("best_dice"))
                else:
                    curve = value.get("curve", [])
                    if curve:
                        if progress is None:
                            progress = curve[-1].get("step", curve[-1].get("epoch"))
                        values = [row.get(config["metric"]) for row in curve if isinstance(row.get(config["metric"]), (int, float))]
                        if values and best_dice is None:
                            best_dice = (max if config["mode"] == "max" else min)(values)
                if progress is not None and best_dice is not None:
                    break
            total_steps = total_steps or job.get("spec", {}).get("params", {}).get("training_budget")
            steps = f"{progress}/{total_steps}" if progress is not None and total_steps is not None else str(progress if progress is not None else "未知")
            print(f"  训练步数={steps} 最佳验证{config['metric']}={best_dice if best_dice is not None else '待评估'} 下一阶段={stage_next}")
    print(
        f"Codex：{'运行中' if active_codex else '未运行'} Session ID={state['session'] or '-'}"
    )
    proxy = ProxyManager(config.get("proxy", {}))
    if not proxy.enabled:
        print("代理：未托管")
    else:
        try:
            snapshot = proxy.status_snapshot()
            print("代理：", proxy.config["url"], "状态见运行状态文件")
        except OSError:
            print("代理：无法读取本机监听状态")
    print("配置 GPU：", ",".join(config["gpus"]))
    try:
        stats = subprocess.check_output(
            [
                "nvidia-smi",
                "-i",
                ",".join(config["gpus"]),
                "--query-gpu=index,utilization.gpu,memory.used,memory.total",
                "--format=csv",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        print(stats.strip())
    except (OSError, subprocess.SubprocessError):
        print("GPU 实时利用率不可用")
    registry = research.read(paths.internal_path(root, "experiment_registry.json"), {})
    counts = {name: sum(row.get("status") == name for row in registry.values()) for name in ("succeeded", "failed", "pending", "running")}
    print("实验计数：", " ".join(f"{name}={counts[name]}" for name in ("succeeded", "failed", "pending", "running")))
    if state.get("notes"):
        print("最近分析：", state["notes"][-1][:500])
    next_stage = state.get("reason") or ("等待当前阶段完成" if state["phase"] in ("model", "batch") else "生成正式训练任务" if state["phase"] in ("ready", "waiting") else "完成合同核验")
    print("后续阶段：", next_stage)


def _log_sources(root, source):
    root = Path(root).resolve()
    internal = paths.internal_dir(root)
    scan_roots = []
    for directory in (internal, root):
        resolved = Path(directory).resolve(strict=False)
        if resolved not in scan_roots:
            scan_roots.append(resolved)
    jobs = set()
    calls = set()

    def contained(path):
        resolved = Path(path).resolve(strict=False)
        return resolved if resolved.is_relative_to(root) else None

    def register(directory):
        if not isinstance(directory, (str, os.PathLike)) or not directory:
            return
        path = Path(directory).expanduser()
        if not path.is_absolute():
            path = root / path
        path = path.resolve(strict=False)
        if not path.is_relative_to(root):
            return
        if path.name.startswith("job-"):
            jobs.add(path)
        elif path.name.startswith("call-"):
            calls.add(path)

    for directory in scan_roots:
        for path in directory.glob("round-*/job-*"):
            resolved = contained(path)
            if path.is_dir() and resolved is not None:
                jobs.add(resolved)
        for pattern in ("call-*", "round-*/call-*"):
            for path in directory.glob(pattern):
                resolved = contained(path)
                if path.is_dir() and resolved is not None:
                    calls.add(resolved)

    try:
        state = research.read(paths.internal_path(root, "state.json"), {}) or {}
    except (OSError, ValueError, TypeError):
        state = {}
    if isinstance(state, dict):
        for folder in state.get("folders", []) if isinstance(state.get("folders", []), list) else []:
            register(folder)
    try:
        dispatch = research.read(paths.internal_path(root, "dispatch.json"), {}) or {}
    except (OSError, ValueError, TypeError):
        dispatch = {}
    if isinstance(dispatch, dict):
        base = dispatch.get("base")
        if isinstance(base, str) and base:
            base_path = Path(base).expanduser()
            if not base_path.is_absolute():
                base_path = root / base_path
            base_path = base_path.resolve(strict=False)
            if base_path.is_relative_to(root) and base_path.is_dir():
                for path in base_path.glob("job-*"):
                    resolved = contained(path)
                    if path.is_dir() and resolved is not None:
                        jobs.add(resolved)
                for path in base_path.glob("call-*"):
                    resolved = contained(path)
                    if path.is_dir() and resolved is not None:
                        calls.add(resolved)
    try:
        registry = research.read(paths.internal_path(root, "experiment_registry.json"), {}) or {}
    except (OSError, ValueError, TypeError):
        registry = {}
    if isinstance(registry, dict):
        for row in registry.values():
            if not isinstance(row, dict):
                continue
            attempts = row.get("attempts", [])
            for attempt in attempts if isinstance(attempts, list) else []:
                if not isinstance(attempt, dict):
                    continue
                register(attempt.get("owner"))
                result = attempt.get("result")
                if isinstance(result, dict):
                    register(result.get("dir"))
                    nested_job = result.get("job")
                    if isinstance(nested_job, dict):
                        register(nested_job.get("dir"))

    def files(directories, *names):
        found = set()
        for directory in directories:
            for name in names:
                path = directory / name
                if path.is_file():
                    resolved = contained(path)
                    if resolved is not None:
                        found.add(resolved)
        return sorted(found, key=lambda item: item.as_posix())

    scheduler = []
    for name in ("scheduler.log", "scheduler.stderr.log", "supervisor.log", "supervisor.stderr.log"):
        for directory in (internal, root):
            candidate = Path(directory) / name
            if candidate.is_file():
                resolved = contained(candidate)
                if resolved is not None:
                    scheduler.append(resolved)
    groups = {
        "scheduler": scheduler,
        "worker": files(jobs, "worker.log", "worker.stderr.log"),
        "codex": files(calls, "events.jsonl", "stderr.log"),
        "train": files(jobs, "train.log", "train.stderr.log"),
        "evaluate": files(jobs, "evaluate.log", "evaluate.stderr.log"),
    }
    if source == "all":
        selected = ["scheduler", "codex", "worker", "train", "evaluate"]
    else:
        selected = [source]
    sources = []
    identities = set()
    for name in selected:
        for path in groups[name]:
            if not path.is_file():
                continue
            try:
                stat = path.stat()
                identity = ("inode", stat.st_dev, stat.st_ino)
            except OSError:
                identity = ("path", path.resolve(strict=False))
            if identity in identities:
                continue
            identities.add(identity)
            sources.append((name, path))
    return sources


def logs(
    root,
    follow=False,
    *,
    source="all",
    experiment=None,
    stage=None,
    level=None,
    raw=False,
    since=None,
    tail=100,
    color="auto",
):
    if source not in ("all", "codex", "scheduler", "worker", "train", "evaluate"):
        raise ValueError("invalid log source")
    if color not in ("auto", "always", "never"):
        raise ValueError("color must be auto, always, or never")
    use_color = color == "always" or (
        color == "auto" and sys.stdout.isatty() and "NO_COLOR" not in os.environ
    )
    color_mode = "always" if use_color else "never"
    since_time = None
    if since:
        try:
            since_time = __import__("datetime").datetime.fromisoformat(
                since.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError("--since expects an ISO date or time") from exc
        if since_time.tzinfo is None:
            since_time = since_time.replace(tzinfo=__import__("datetime").timezone.utc)

    readers = {}
    adapters = {}
    sequences = {}
    printed = set()
    omitted = {}
    omitted_sources = {}
    shown_counts = {}
    compact_default = (
        source == "all" and not any((experiment, stage, level, raw, since))
    )

    def default_visible(record):
        if not compact_default:
            return True
        category = record.get("source")
        body = str(record.get("body", ""))
        if category == "scheduler":
            return record.get("level") == "error" or bool(__import__("re").search(
                r"phase=|进程=已结束|Codex exit=|exception|恢复|recovery|paused|done|failed|错误|异常|notification|invalid model output",
                body, __import__("re").I,
            ))
        if category in ("train", "evaluate", "worker"):
            return True
        if category == "codex":
            return record.get("type") in ("codex_message", "command", "file_change", "error", "unknown")
        return True

    def emit(name, path, lines):
        seq = sequences.get(path, 0)
        records = []
        for raw_line in lines:
            if path.name == "events.jsonl":
                adapter = adapters.setdefault(path, eventlog.EventAdapter())
                record = adapter.codex(raw_line, task=root.name, path=path, seq=seq)
                record["sequence"] = seq
            else:
                record = eventlog.normalize_text(
                    raw_line,
                    source="scheduler" if path.name == "scheduler.log" else name,
                    task=root.name,
                    path=path,
                    seq=seq,
                )
                if path.name.endswith(".stderr.log") or path.name == "stderr.log":
                    record["body"] = "stderr: " + str(record.get("body", ""))
            job_file = path.parent / "job.json"
            if job_file.is_file():
                try:
                    job = lab.read(job_file) or {}
                except (OSError, ValueError):
                    job = {}
                if isinstance(job, dict):
                    record["experiment"] = job.get("experiment_id")
                    record["attempt"] = job.get("attempt")
                    if record.get("stage") is None and path.name.startswith(("train", "evaluate")):
                        record["stage"] = "train" if path.name.startswith("train") else "evaluate"
            seq += 1
            if experiment and record.get("experiment") not in (None, experiment):
                continue
            if stage and record.get("stage") not in (None, stage):
                continue
            if level and record.get("level") != level:
                continue
            if since_time and record.get("occurred_at"):
                try:
                    happened = __import__("datetime").datetime.fromisoformat(
                        record["occurred_at"].replace("Z", "+00:00")
                    )
                    if happened.tzinfo is None:
                        happened = happened.replace(tzinfo=__import__("datetime").timezone.utc)
                    if happened < since_time:
                        continue
                except ValueError:
                    pass
            if not default_visible(record):
                omitted[path] = omitted.get(path, 0) + 1
                omitted_sources[path] = name
                continue
            if compact_default and name in ("train", "evaluate", "worker"):
                if shown_counts.get(path, 0) >= 20:
                    omitted[path] = omitted.get(path, 0) + 1
                    omitted_sources[path] = name
                    continue
                shown_counts[path] = shown_counts.get(path, 0) + 1
            records.append(record)
        sequences[path] = seq
        if not records:
            return
        if path not in printed:
            print(f"==> {path.relative_to(root)} <==", flush=True)
            printed.add(path)
        for record in records:
            text = eventlog.format_record(record, color=color_mode, raw=raw)
            print(text, flush=True)

    try:
        # Stable source order is scheduler, Codex, worker, train, evaluate; each reader
        # independently preserves its original record order.
        while True:
            sources = _log_sources(root, source)
            for name, path in sources:
                reader = readers.get(path)
                if reader is None:
                    reader = readers[path] = eventlog.IncrementalLineReader(path, tail=tail)
                    lines = reader.initial()
                else:
                    lines = reader.poll()
                emit(name, path, lines)
            if omitted:
                for path in sorted(omitted):
                    count = omitted.pop(path)
                    if count:
                        print(f"[…省略 {count} 条常规输出；完整记录见 {path.relative_to(root)}，使用 --source {omitted_sources.pop(path, path.stem)} --raw 查询]", flush=True)
            if not follow:
                return
            time.sleep(0.5)
    finally:
        for reader in readers.values():
            reader.close()


def experiment_rows():
    rows = []
    for root in paths.iter_run_roots(STORE):
        path = paths.internal_path(root, "experiment_registry.json")
        if not path.is_file():
            continue
        for row in research.read(path, {}).values():
            rows.append((root, row))
    return rows


def select_experiment(identifier):
    parts = identifier.split("/")
    if len(parts) == 3:
        project, task, eid = parts
        matches = [(root, row) for root, row in experiment_rows() if row.get("project_slug") == project and row.get("task_slug") == task and row.get("experiment_id") == eid]
    else:
        matches = [(root, row) for root, row in experiment_rows() if row.get("experiment_id") == identifier]
    if not matches:
        raise ValueError("找不到实验 " + identifier)
    if len(matches) > 1:
        raise ValueError("实验名跨任务重复；请先用 experiments 查看 project/task")
    return matches[0]


def experiments_command(action, identifiers):
    if action in (None, "list"):
        for root, row in experiment_rows():
            attempts = row.get("attempts", [])
            duration = attempts[-1].get("duration_seconds", "-") if attempts else "-"
            print(
                row.get("project_slug", "legacy"),
                row.get("task_slug", root.name),
                row["experiment_id"],
                row.get("method"),
                row.get("status"),
                json.dumps(row.get("metrics", {}), ensure_ascii=False),
                duration,
            )
        return
    if action == "show":
        _, row = select_experiment(identifiers[0])
        print(json.dumps(row, ensure_ascii=False, indent=2))
        return
    _, left = select_experiment(identifiers[0])
    _, right = select_experiment(identifiers[1])
    print(json.dumps(analysis_engine.compare_rows(left, right), ensure_ascii=False, indent=2))


def storage_command(action, execute=False):
    if action == "gc":
        print(storage_tools.render(storage_tools.collect(STORE, dry_run=not execute)))
    else:
        value = storage_tools.inventory(STORE)
        if action == "status":
            value = {
                "project_count": len(value["projects"]),
                "snapshot_count": sum(len(project["snapshots"]) for project in value["projects"]),
                "totals": value["totals"],
                "reclaimable_bytes": value["reclaimable_bytes"],
            }
        print(storage_tools.render(value))


def main():
    parser = argparse.ArgumentParser(
        prog="codex-agent", description="管理当前项目的 Codex Lab 实验"
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser(
        "mail-setup", help="本机密钥环设置 QQ 邮箱授权码，验证登录并补发通知"
    )
    commands.add_parser("mail-retry", help="补发未发送的任务通知")
    commands.add_parser("mail-status", help="查看收件配置、密钥环状态和持久通知队列")
    watchdog = commands.add_parser("watchdog", help="核对当前任务的停滞/暂停通知，不启动实验")
    watchdog_scope = watchdog.add_mutually_exclusive_group()
    watchdog_scope.add_argument("--project", type=Path, default=Path.cwd())
    watchdog_scope.add_argument("--all", action="store_true", help="检查所有项目的当前任务（适用独立定时器）")
    proxy = commands.add_parser("proxy", help="管理本机共享代理的人工占用")
    proxy.add_argument("proxy_action", choices=("keep-on", "auto", "status"))
    storage_parser = commands.add_parser("storage", help="审计及安全清理 Agent 存储")
    storage_parser.add_argument("storage_action", choices=("status", "inspect", "gc"))
    storage_parser.add_argument("--dry-run", action="store_true")
    storage_parser.add_argument("--execute", action="store_true", help="执行已审核的安全回收清单")
    experiments = commands.add_parser("experiments", help="列出、查看或比较科研实验")
    experiments.add_argument("experiment_action", nargs="?", choices=("list", "show", "compare"))
    experiments.add_argument("identifiers", nargs="*")
    migrate = commands.add_parser("migrate", help="旧任务迁移检查；默认只输出 dry-run 计划")
    migrate.add_argument("source", type=Path)
    migrate.add_argument("--execute", action="store_true", help="执行已显示的迁移计划")
    migrate.add_argument("--json", action="store_true")
    migrate.add_argument("--project-map", help="显式映射旧绝对项目路径 NEW；格式 OLD=NEW，仅匹配该一条路径")
    doctor = commands.add_parser(
        "doctor",
        help="只读检查本机安装、路径和 Codex 参数；自修复目前只生成候选补丁",
        description="维护会话当前只会保存并验证候选补丁，不会自动部署修复。",
    )
    doctor.add_argument("--project", type=Path, help="检查科研项目的当前任务、持久配置和项目选项")
    doctor.add_argument("--smoke", action="store_true", help="显式执行一次真实 Codex 只读调用，使用生产 schema 和调用参数")
    for action in ("start", "status", "logs", "stop", "resume", "list", "init"):
        command = commands.add_parser(action)
        if action != "list":
            command.add_argument("--project", type=Path, default=Path.cwd())
        if action == "start":
            command.add_argument("--task", type=Path, default=Path("task.md"))
            command.add_argument("--config", type=Path)
        if action == "logs":
            command.add_argument("-f", "--follow", action="store_true")
            command.add_argument("--source", choices=("codex", "scheduler", "worker", "train", "evaluate"), default="all")
            command.add_argument("--experiment")
            command.add_argument("--stage", choices=("train", "evaluate"))
            command.add_argument("--level", choices=("debug", "info", "warning", "error"))
            command.add_argument("--raw", action="store_true")
            command.add_argument("--since")
            command.add_argument("--tail", type=int, default=100)
            command.add_argument("--color", choices=("auto", "always", "never"), default="auto")
        if action == "resume":
            options = command.add_mutually_exclusive_group()
            options.add_argument(
                "--reload-config",
                action="store_true",
                help="重载项目 YAML 并启用轮次间热更新；安全停止中则排队",
            )
            options.add_argument(
                "--conda", help="仅在安全阶段显式更换后续训练和评估环境"
            )
    args = parser.parse_args()
    if args.action in ("mail-setup", "mail-retry", "mail-status"):
        action = {"mail-setup": "setup", "mail-retry": "flush --force",
                  "mail-status": "status --check-keyring"}[args.action]
        python = lab.mail_notice.mail_runtime_python()
        os.execv(
            python,
            [python, "-I", str(lab.HERE / "mail_notice.py"), *action.split()],
        )
    if args.action == "watchdog":
        import supervisor
        roots = []
        if args.all:
            # Only current runs, never bulk notify obsolete experiment history.
            for directory in STORE.iterdir() if STORE.is_dir() else []:
                if directory.is_dir() and not directory.is_symlink():
                    try:
                        root = current(directory)
                    except (OSError, ValueError, TypeError, KeyError):
                        continue
                    if root and Path(root).resolve().is_relative_to(directory.resolve()):
                        roots.append(root)
        else:
            root = current(location(args.project.resolve()))
            if root is None:
                parser.error("该项目尚无任务")
            roots.append(root)
        for root in roots:
            try:
                result = supervisor.watchdog_check(root)
            except (OSError, ValueError, TypeError) as exc:
                result = "watchdog_check_failed:" + type(exc).__name__
            print(str(root), result)
        # If a detached dispatcher died, an independent timer also revives
        # any due durable outbox, even when the current task already notified.
        if lab.mail_notice._pending_retry_deadline() is not None:
            lab.mail_notice.kick()
        return
    if args.action in ("start", "resume"):
        lab.mail_notice.kick()
    if args.action == "proxy":
        proxy_command(args.proxy_action)
        return
    if args.action == "storage":
        if args.storage_action != "gc" and (args.dry_run or args.execute):
            parser.error("gc 以外的 storage 命令不接受执行选项")
        if args.dry_run and args.execute:
            parser.error("--dry-run 与 --execute 不能同时使用")
        storage_command(args.storage_action, args.storage_action == "gc" and args.execute)
        return
    if args.action == "experiments":
        required = {None: 0, "list": 0, "show": 1, "compare": 2}[args.experiment_action]
        if len(args.identifiers) != required:
            parser.error(f"{args.experiment_action or 'list'} 需要 {required} 个实验 ID")
        experiments_command(args.experiment_action, args.identifiers)
        return
    if args.action == "doctor":
        result = doctor_tools.inspect(smoke=args.smoke, project=args.project)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1
    if args.action == "migrate":
        project_map = None
        if args.project_map:
            old, separator, new = args.project_map.partition("=")
            if not separator or not old or not new:
                parser.error("--project-map 格式必须为 OLD=NEW")
            project_map = (old, new)
        plan = migration.plan(args.source, project_map=project_map)
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        else:
            print("迁移计划（默认 dry-run；源目录保持不变）")
            print(f"源：{plan['source']}\n目标：{plan['target']}\n快照库：{plan['snapshot_target']}")
            print(f"预计复制：{plan['estimated_bytes']} bytes（运行数据 {plan['run_bytes']}，代码快照 {plan['snapshot_bytes']}）")
            print(f"目标可用空间：{plan['available_bytes']} bytes")
            print(f"跨文件系统：{'是' if plan['cross_device'] else '否'}")
            if plan.get("project_mapping"):
                print(f"显式项目路径映射：{plan['project_mapping']['from']} -> {plan['project_mapping']['to']}")
            print("冲突：" + ("；".join(plan['conflicts']) if plan['conflicts'] else "无"))
            for check in plan.get("reference_checks", []):
                print("核对：" + json.dumps(check, ensure_ascii=False, sort_keys=True))
            if plan.get("resumable_staging"):
                print("发现匹配的迁移暂存目录，可继续校验和发布。")
            if plan.get("published_pending_pointer"):
                print("发现已校验的目标目录；仅在旧 current 指针仍指向源任务时补齐指针切换。")
            print("预计操作：")
            for operation in plan["operations"]:
                print("  - " + operation)
        if args.execute:
            target = migration.execute(plan)
            print("迁移已校验并发布：", target)
        else:
            print("dry-run 未写入文件；确认计划后加 --execute 执行。")
        return
    if args.action == "list":
        for root in paths.iter_run_roots(STORE):
            print(lab.read(paths.internal_path(root, "config.json"))["project"], root.name, summary(root))
        return
    project = args.project.resolve()
    if args.action == "init":
        with (project / "task.md").open("x") as stream:
            stream.write((lab.HERE / "templates/task.md").read_text())
        print(project / "task.md")
        return
    if STORE.is_symlink() and not STORE.is_dir():
        parser.error("实验存储不可用，请检查数据盘挂载和软链接")
    if args.action == "start":
        if (
            not project.is_dir()
            or STORE.is_relative_to(project)
            or project.is_relative_to(STORE)
            or STORE.resolve().is_relative_to(project)
            or project.is_relative_to(STORE.resolve())
        ):
            parser.error("请指定独立的科研项目目录，不能与任务存储目录重叠")
        directory = paths.resolve_project(project)
    else:
        directory = location(project)
    if not directory.exists():
        parser.error("该项目尚无任务")
    with locked(directory / "project.lock"):
        root = current(directory)
        if args.action == "start":
            return start(args, project, directory, root)
        if not root:
            parser.error("该项目尚无任务")
        if args.action in ("stop", "resume"):
            if lab.read(paths.internal_path(root, "state.json"))["phase"] == "done":
                parser.error("任务已完成，不会重复执行")
            if args.action == "stop":
                (paths.internal_path(root, "pending-resume.json")).unlink(missing_ok=True)
                (paths.internal_path(root, "STOP")).touch()
                lab.log_event(root, "stop requested")
                print("已请求安全停止，等待当前阶段完成")
                return
            return background(root, project, "resume", args.conda, args.reload_config)
    if args.action == "logs":
        logs(
            root,
            args.follow,
            source=args.source,
            experiment=args.experiment,
            stage=args.stage,
            level=args.level,
            raw=args.raw,
            since=args.since,
            tail=args.tail,
            color=args.color,
        )
    else:
        status(root)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["_after_stop"]:
            after_stop(Path(sys.argv[2]), sys.argv[3])
        else:
            sys.exit(main())
    except (ValueError, OSError, KeyError, ProxyError) as exc:
        sys.exit(f"codex-agent: {exc}")
    except KeyboardInterrupt:
        pass
