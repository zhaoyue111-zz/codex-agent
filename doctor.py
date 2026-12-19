"""Read-only installation and local Codex CLI diagnostics."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import lab
import paths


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
    if smoke:
        if not capabilities:
            add("codex_smoke", False, "skipped because CLI capability checks failed")
        else:
            command = [config.get("codex", "codex"), "exec"]
            help_text = capabilities["exec_help"]
            if "--sandbox" in help_text:
                command.extend(["--sandbox", "read-only"])
            if config.get("model") and "--model" in help_text:
                command.extend(["--model", config["model"]])
            if config.get("reasoning_effort") and "-c, --config" in help_text:
                command.extend(["-c", "model_reasoning_effort=\"" + config["reasoning_effort"] + "\""])
            if "--json" in help_text:
                command.append("--json")
            if "--skip-git-repo-check" in help_text:
                command.append("--skip-git-repo-check")
            command.append("-")
            try:
                run = subprocess.run(command, input="Reply with the single word OK.\n", cwd=paths.SOURCE, capture_output=True, text=True, timeout=90)
                add("codex_smoke", run.returncode == 0, f"exit={run.returncode}; output omitted")
            except subprocess.TimeoutExpired:
                add("codex_smoke", False, "timed out after 90 seconds")
    return {"ok": all(item["ok"] for item in checks), "smoke_requested": smoke, "checks": checks}


def _module_exists(name):
    import importlib.util
    return importlib.util.find_spec(name) is not None


def main(argv=None):
    parser = argparse.ArgumentParser(prog="codex-agent doctor")
    parser.add_argument("--smoke", action="store_true", help="explicitly make one real read-only Codex model call")
    args = parser.parse_args(argv)
    result = inspect(smoke=args.smoke)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1

