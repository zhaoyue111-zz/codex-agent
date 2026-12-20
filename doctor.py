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

import lab
import paths
import protocol


def inspect(*, smoke=False):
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
        + "; outbox=" + json.dumps(mail["counts"], ensure_ascii=False),
    )
    if smoke:
        if not capabilities:
            add("codex_smoke", False, "skipped because CLI capability checks failed")
        elif "--output-schema" not in capabilities["exec_help"]:
            add("codex_smoke", False, "CLI lacks --output-schema; production schema cannot be exercised")
        elif "read-only" not in capabilities["exec_help"]:
            add("codex_smoke", False, "CLI help does not advertise the read-only sandbox; no call was attempted")
        else:
            try:
                smoke_config = lab.normalize_config(config)
                project = Path(smoke_config["project"]).expanduser()
                if not project.is_absolute():
                    project = (config_file.parent / project).resolve()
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
    return {"ok": all(item["ok"] for item in checks), "smoke_requested": smoke, "checks": checks}


def _module_exists(name):
    import importlib.util
    return importlib.util.find_spec(name) is not None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="codex-agent doctor")
    parser.add_argument("--smoke", action="store_true", help="explicitly make one read-only Codex call using the production schema and command builder")
    args = parser.parse_args(argv)
    result = inspect(smoke=args.smoke)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1

