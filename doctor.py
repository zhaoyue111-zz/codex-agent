"""Read-only installation and local Codex CLI diagnostics."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import hashlib

import lab
import paths
import protocol


def _current_task(project):
    """Find the selected project's saved current run without creating storage."""
    candidates = []
    try:
        candidates.append(paths.preview_project(project))
        candidates.append(paths.legacy_project(project))
    except (OSError, ValueError):
        return None, None
    for root in candidates:
        pointer = root / "current.json"
        if not pointer.is_file():
            continue
        try:
            value = json.loads(pointer.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                if (root / "project.json").is_file():
                    run = paths.get_current(root)
                else:
                    relative = Path(value["run"])
                    if relative.is_absolute() or ".." in relative.parts:
                        raise ValueError("unsafe current task pointer")
                    run = (root / relative).resolve()
            elif isinstance(value, str):
                relative = Path(value)
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("unsafe current task pointer")
                run = (root / relative).resolve()
            else:
                raise ValueError("invalid current task pointer")
            if not run.is_relative_to(root.resolve()) or not paths.internal_path(run, "state.json").is_file():
                raise ValueError("current task pointer target is missing or outside project")
            return root, run
        except (OSError, KeyError, TypeError, ValueError) as exc:
            return root, exc
    return None, None


def _project_config(project, global_config):
    """Resolve the effective read-only config for an explicit research project."""
    result = {
        "selected": True,
        "path": str(project),
        "storage": None,
        "task": None,
        "phase": None,
        "reason": None,
        "run_directory": None,
        "configuration_source": None,
        "project_options": None,
        "model": None,
        "config": None,
    }
    if not project.is_dir():
        raise ValueError(f"project directory is unavailable: {project}")

    storage_root, run = _current_task(project)
    if isinstance(run, Exception):
        raise ValueError(f"current task pointer is invalid in {storage_root}: {run}")
    result["storage"] = str(storage_root) if storage_root else None
    options_path = project / "codex-agent.yaml"
    if run is not None:
        config_path = paths.internal_path(run, "config.json")
        try:
            saved = lab.read(config_path)
            state = lab.read(paths.internal_path(run, "state.json"))
            if not isinstance(state, dict):
                raise ValueError("current task state is not a mapping")
            if Path(saved["project"]).expanduser().resolve() != project:
                raise ValueError("saved task configuration belongs to another project")
            config = lab.normalize_config(saved)
            lab.validate_config(config)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"saved current task configuration is invalid: {type(exc).__name__}: {exc}") from exc
        result.update(
            task=config.get("task_slug", run.parent.name),
            phase=state.get("phase"),
            reason=state.get("reason"),
            run_directory=str(run),
            configuration_source=str(config_path),
        )
        options_info = {"path": str(options_path), "exists": options_path.is_file(),
                        "applied": False, "matches_saved_hash": None}
        if options_path.is_file():
            try:
                digest = hashlib.sha256(options_path.read_bytes()).hexdigest()
                options_info["sha256"] = digest
                options_info["matches_saved_hash"] = digest == config.get("project_options_sha256")
            except OSError as exc:
                raise ValueError(f"cannot read project options: {type(exc).__name__}") from exc
        if config.get("auto_reload"):
            try:
                refreshed = lab.updated_config(config, force=False)
                options_info["applied"] = refreshed != config
                config = refreshed
            except (OSError, TypeError, ValueError) as exc:
                raise ValueError(f"current task project options are invalid: {type(exc).__name__}: {exc}") from exc
        result["project_options"] = options_info
    else:
        config = lab.normalize_config(global_config)
        config["project"] = str(project)
        result["configuration_source"] = "global configuration (in-memory project path override)"
        options_info = {"path": str(options_path), "exists": options_path.is_file(),
                        "applied": False, "matches_saved_hash": None}
        if options_path.is_file():
            try:
                lab.project_options(config, options_path)
                options_info["applied"] = True
                options_info["sha256"] = config.get("project_options_sha256")
            except (OSError, TypeError, ValueError) as exc:
                raise ValueError(f"project options are invalid: {type(exc).__name__}: {exc}") from exc
        lab.validate_config(config)
        result["project_options"] = options_info
    result["config"] = config
    result["model"] = config.get("model", "inherited from Codex CLI")
    return result


def _controller_check(config):
    proxy = config.get("proxy", {}) if isinstance(config, dict) else {}
    if not isinstance(proxy, dict) or not proxy.get("enabled"):
        return True, "proxy controller check skipped; proxy management is disabled"
    from mihomo_control import ControllerError, MihomoController, resolve_controller

    endpoint, detail = resolve_controller({"controller": proxy.get("controller", {})}, persist_secret=False)
    if endpoint is None:
        prefix = "external controller disabled in "
        if str(detail).startswith(prefix):
            return False, f"address=<disabled>; source={str(detail)[len(prefix):]}"
        return False, str(detail)
    try:
        MihomoController(endpoint).proxies()
    except (ControllerError, OSError, ValueError) as exc:
        return False, f"address={endpoint.url}; source={endpoint.source}; {type(exc).__name__}: {exc}"
    return True, f"address={endpoint.url}; source={endpoint.source}; GET /proxies succeeded"


def inspect(*, smoke=False, project=None):
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})

    add("python", sys.version_info >= (3, 10), sys.version.split()[0])
    add("source", paths.SOURCE.is_dir(), paths.SOURCE)
    add("data_root", not paths.DATA_ROOT.resolve().is_relative_to(paths.SOURCE), paths.DATA_ROOT)
    writable_probe = paths.DATA_ROOT
    while not writable_probe.exists() and writable_probe != writable_probe.parent:
        writable_probe = writable_probe.parent
    add("data_root_writable", os.access(writable_probe, os.W_OK), f"nearest existing parent {writable_probe}; doctor did not create directories")
    add("config_directory", not paths.CONFIG.resolve().is_relative_to(paths.SOURCE), paths.CONFIG)
    config_probe = paths.CONFIG
    while not config_probe.exists() and config_probe != config_probe.parent:
        config_probe = config_probe.parent
    add("config_directory_permissions", os.access(config_probe, os.R_OK | os.W_OK), f"nearest existing parent {config_probe}; doctor did not create directories")
    config_file = paths.config_file()
    project_info = {"selected": False, "path": None, "storage": None, "task": None,
                    "phase": None, "reason": None,
                    "run_directory": None, "configuration_source": str(config_file),
                    "project_options": None, "model": None, "config": None}
    try:
        import yaml
        config = yaml.safe_load(config_file.read_text()) or {}
        add("config", isinstance(config, dict), config_file)
        if isinstance(config, dict):
            try:
                lab.validate_config(lab.normalize_config(config))
                add("config_validation", True, "normalized settings satisfy the local Agent contract")
            except (KeyError, TypeError, ValueError) as exc:
                add("config_validation", False, f"{type(exc).__name__}: {exc}")
        else:
            add("config_validation", False, "configuration root must be a mapping")
        binary = config.get("codex", "codex")
        add("codex_binary", bool(shutil.which(binary) or Path(binary).is_file()), binary)
        if shutil.which(binary) or Path(binary).is_file():
            capabilities = lab.inspect_codex(binary)
            try:
                lab.check_codex_capabilities(config, capabilities)
                add("codex_exec_arguments", True, capabilities["version"])
            except lab.CodexCapabilityError as exc:
                add("codex_exec_arguments", False, exc)
        else:
            capabilities = None
            add("codex_exec_arguments", False, "Codex CLI unavailable; no invocation attempted")
        if project is None:
            add("project_selection", True,
                "no research project selected; the global config project value is not treated as a current task; pass --project PATH")
        else:
            try:
                selected = Path(project).expanduser().resolve(strict=True)
                project_info = _project_config(selected, config)
                option_info = project_info["project_options"]
                add("project_selection", True,
                    f"project={project_info['path']}; task={project_info['task'] or 'no saved current task'}; "
                    f"phase={project_info['phase'] or 'unknown'}; reason={project_info['reason'] or 'none'}; "
                    f"configuration source={project_info['configuration_source']}; "
                    f"project options={option_info['path']} (exists={option_info['exists']}, applied={option_info['applied']}); "
                    f"model={project_info['model']}")
                add("project_config_validation", True, "effective project configuration is valid")
            except (OSError, TypeError, ValueError) as exc:
                project_info.update(path=str(Path(project).expanduser()), error=f"{type(exc).__name__}: {exc}")
                add("project_selection", False, project_info["error"])
                add("project_config_validation", False, "no effective project configuration available")
    except Exception as exc:
        config = {}
        capabilities = None
        add("config", False, f"{type(exc).__name__}: {exc}")
    add("pytest", bool(shutil.which("pytest") or _module_exists("pytest")), "pytest available for local regressions")
    add("maintenance_auto_repair", True, "partial self-repair only: candidate patches are saved for review; no automatic deployment")
    mail = lab.mail_notice.status_snapshot(check_keyring=True)
    add(
        "mail_notification_config",
        mail["recipient_configured"],
        "recipient source=" + (mail["recipient_source"] or "none")
        + "; checked=" + ", ".join(mail["checked_paths"])
        + "; priority=" + mail["recipient_priority"]
        + "; credential=" + mail["credential_status"]
        + "; credential_python=" + str(mail.get("credential_python", "unknown"))
        + "; dispatcher_python=" + str(mail.get("dispatcher_python", "unknown"))
        + "; outbox=" + json.dumps(mail["counts"], ensure_ascii=False),
    )
    if config:
        controller_ok, controller_detail = _controller_check(
            project_info["config"] if project_info.get("config") else config
        )
        add("proxy_controller", controller_ok, controller_detail)
    if smoke:
        if not capabilities:
            add("codex_smoke", False, "skipped because CLI capability checks failed")
        elif "--output-schema" not in capabilities["exec_help"]:
            add("codex_smoke", False, "CLI lacks --output-schema; production schema cannot be exercised")
        elif "read-only" not in capabilities["exec_help"]:
            add("codex_smoke", False, "CLI help does not advertise the read-only sandbox; no call was attempted")
        elif not project_info.get("selected") or project_info.get("config") is None:
            add("codex_smoke", False, "no valid explicit project selection; use doctor --project PATH --smoke")
        else:
            try:
                smoke_config = project_info["config"]
                project = Path(smoke_config["project"]).expanduser()
                if not project.is_dir():
                    raise ValueError(f"configured research cwd is unavailable: {project}")
                with tempfile.TemporaryDirectory(prefix="codex-agent-doctor-") as temporary:
                    folder = Path(temporary)
                    command, _requested_model = lab.codex_command(
                        smoke_config,
                        {"session": None, "history": [], "repairs": 0},
                        folder,
                        capabilities,
                        sandbox="read-only",
                    )
                    nullable_updates = {name: None for name in protocol.UPDATE_FIELDS}
                    prompt = json.dumps({
                        "analysis": "Read-only doctor schema smoke response.",
                        "jobs": [],
                        "research_updates": nullable_updates,
                    }, ensure_ascii=False)
                    run = subprocess.run(command, input=prompt, cwd=project, capture_output=True, text=True, timeout=90)
                    if run.returncode == 0:
                        answer = lab.read(folder / "answer.json")
                        protocol.validate_answer(answer)
                    add("codex_smoke", run.returncode == 0, f"production command/schema used; exit={run.returncode}; output omitted")
            except subprocess.TimeoutExpired:
                add("codex_smoke", False, "timed out after 90 seconds")
            except (OSError, ValueError, protocol.OutputValidationError, lab.CodexCapabilityError) as exc:
                add("codex_smoke", False, f"{type(exc).__name__}: {exc}")
    return {"ok": all(item["ok"] for item in checks), "smoke_requested": smoke,
            "project": {key: value for key, value in project_info.items() if key != "config"},
            "checks": checks}


def _module_exists(name):
    import importlib.util
    return importlib.util.find_spec(name) is not None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="codex-agent doctor")
    parser.add_argument("--project", type=Path, help="检查此科研项目的当前任务、持久配置与项目选项")
    parser.add_argument("--smoke", action="store_true", help="explicitly make one read-only Codex call using the production schema and command builder")
    args = parser.parse_args(argv)
    result = inspect(smoke=args.smoke, project=args.project)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1

