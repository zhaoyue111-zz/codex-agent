"""Central path policy for source, private configuration, and external run data.

Legacy CODEX_AGENT_HOME/CODEX_LAB_HOME are retained for isolated test and older
installations. New installations use CODEX_AGENT_DATA_DIR or ~/zy/codex-agent-data.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid


SOURCE = Path(__file__).resolve().parent
_legacy_home = os.environ.get("CODEX_AGENT_HOME") or os.environ.get("CODEX_LAB_HOME")
if os.environ.get("CODEX_AGENT_DATA_DIR"):
    DATA_ROOT = Path(os.environ["CODEX_AGENT_DATA_DIR"]).expanduser().resolve()
elif _legacy_home:
    # Preserve the old override contract used by isolated harnesses.
    DATA_ROOT = (Path(_legacy_home).expanduser() / "runtime-state").resolve()
else:
    DATA_ROOT = (Path.home() / "zy" / "codex-agent-data").resolve()

if os.environ.get("CODEX_AGENT_CONFIG_DIR"):
    CONFIG = Path(os.environ["CODEX_AGENT_CONFIG_DIR"]).expanduser().resolve()
elif _legacy_home:
    CONFIG = (Path(_legacy_home).expanduser() / "private-config").resolve()
else:
    _xdg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    CONFIG = (_xdg / "codex-agent").resolve()

STATE = DATA_ROOT  # Compatibility alias for earlier imports.
PROJECTS = DATA_ROOT / "projects"
SOURCE_PRIVATE_CONFIG = SOURCE / "private-config"  # read-only legacy fallback
INTERNAL_FILES = {
    "state.json", "config.json", "task.md", "AGENTS.md", "experiment_registry.json",
    "findings.md", "failed_approaches.md", "unresolved_questions.md", "next_decisions.md",
    "hypotheses.json", "completion_evidence.json", "analysis_report.md", "ablation_report.md",
    "hypothesis_report.md", "failure_report.md", "public_artifacts.json", "dispatch.json", "dispatch.lock",
    "dispatch_failure.json", "migration.lock", "scheduler.lock", "scheduler.log", "scheduler.stderr.log", "scheduler.pid.json", "STOP",
    "pending-resume.json", "supplemental_plans.json", "cache_dependencies.json", ".research.lock",
    "research_report.md", "report.md",
    "failures.jsonl", "recovery.jsonl",
    "supervisor.lock", "supervisor.pid.json", "supervisor-state.json",
    "supervisor.log", "supervisor.stderr.log", "scheduler.pid.json", "maintenance-candidate.json",
}

if _legacy_home:
    LEGACY_PROJECTS = Path(_legacy_home).expanduser() / "runtime-state" / "history-data" / "projects"
else:
    LEGACY_PROJECTS = SOURCE / "runtime-state" / "history-data" / "projects"


def slug(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-") or "project"
    return text[:63].rstrip("-") or "project"


def config_file() -> Path:
    candidates = (
        CONFIG / "config.yaml",
        SOURCE_PRIVATE_CONFIG / "config.yaml",
        SOURCE / "config.yaml",
    )
    return next((path for path in candidates if path.is_file()), candidates[-1])


def mail_to_candidates() -> tuple[Path, ...]:
    """Current private config wins; the source-tree legacy file remains readable."""
    candidates = (CONFIG / "mail-to", SOURCE_PRIVATE_CONFIG / "mail-to")
    result = []
    for path in candidates:
        resolved = path.resolve()
        if resolved not in result:
            result.append(resolved)
    return tuple(result)


def project_identity(source: Path) -> tuple[str, Path]:
    canonical = Path(source).expanduser().resolve(strict=True)
    if not canonical.is_dir():
        raise ValueError(f"project is not a directory: {canonical}")
    identity = hashlib.sha256(os.fsencode(str(canonical))).hexdigest()
    return identity, canonical


@contextmanager
def _project_lock():
    DATA_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = DATA_ROOT / ".projects.lock"
    with lock_path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def resolve_project(source: Path, display_name: str | None = None) -> Path:
    """Return a readable, collision-safe project directory outside source."""
    if Path(PROJECTS).expanduser().resolve(strict=False).is_relative_to(SOURCE):
        raise ValueError("project runtime data root must be outside the Agent source tree")
    identity, canonical = project_identity(source)
    name = slug(display_name or canonical.name)
    PROJECTS.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = PROJECTS / f"{name}--{identity[:10]}"
    with _project_lock():
        if target.exists():
            metadata_path = target / "project.json"
            if not metadata_path.is_file():
                raise ValueError(f"project storage collision without identity metadata: {target}")
            metadata = json.loads(metadata_path.read_text())
            if metadata.get("project_id") != identity or metadata.get("source") != str(canonical):
                raise ValueError(f"project identity conflict at {target}")
            return target
        target.mkdir(mode=0o700)
        metadata = {
            "project_id": identity,
            "display_name": display_name or canonical.name,
            "source": str(canonical),
            "created_at": time.time(),
            "schema_version": 1,
        }
        temporary = target / ("project.json." + uuid.uuid4().hex + ".tmp")
        temporary.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
        temporary.replace(target / "project.json")
    return target


def preview_project(source: Path, display_name: str | None = None) -> Path:
    """Calculate the project directory without creating or touching anything."""
    identity, canonical = project_identity(source)
    return PROJECTS / f"{slug(display_name or canonical.name)}--{identity[:10]}"


def legacy_project(source: Path) -> Path:
    """Locate the historical hash-named project directory without creating it."""
    canonical = Path(source).expanduser().resolve(strict=True)
    legacy_id = hashlib.sha256(os.fsencode(str(canonical))).hexdigest()
    return LEGACY_PROJECTS / legacy_id


def task_run_path(project_root: Path, task_name: str, run_id: str | None = None) -> Path:
    if Path(project_root).expanduser().resolve(strict=False).is_relative_to(SOURCE):
        raise ValueError("task run data must be outside the Agent source tree")
    task_slug = slug(task_name)
    if run_id is None:
        run_id = time.strftime("%Y%m%d-%H%M%S") + "--" + uuid.uuid4().hex[:8]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid run ID")
    return Path(project_root) / "tasks" / task_slug / run_id


def snapshot_store(config: dict, run_root: Path) -> Path:
    """Resolve one snapshot location for acquisition, validation, release and GC."""
    run_root = Path(run_root).resolve()
    configured = config.get("snapshot_store")
    if configured:
        candidate = Path(configured).expanduser()
        if not candidate.is_absolute():
            candidate = Path(config.get("project", run_root)) / candidate
        candidate = candidate.resolve()
    else:
        if run_root.parent.parent.name == "tasks":
            project_data = run_root.parent.parent.parent
            candidate = project_data / "code-versions"
        else:
            candidate = run_root / "code_versions"
    new_layout = run_root.parent.parent.name == "tasks"
    if new_layout and candidate.is_relative_to(SOURCE):
        raise ValueError("new task snapshot_store must be outside the Agent source tree")
    return candidate


def is_new_run(path: Path) -> bool:
    path = Path(path)
    return path.parent.parent.name == "tasks" and (path / ".internal").is_dir()


def internal_dir(run_root: Path, *, create=False) -> Path:
    root = Path(run_root)
    directory = root / ".internal" if root.parent.parent.name == "tasks" else root
    if create:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def internal_path(run_root: Path, name: str) -> Path:
    if name not in INTERNAL_FILES:
        return Path(run_root) / name
    return internal_dir(run_root) / name


def map_internal_file(path: Path) -> Path:
    """Map compatibility root-level internal file references into .internal."""
    path = Path(path)
    if path.name not in INTERNAL_FILES:
        return path
    parent = path.parent
    if parent.parent.parent.name == "tasks":
        return internal_dir(parent) / path.name
    return path


def set_current(project_root: Path, run_root: Path, task_slug: str, *, only_if_absent=False) -> bool:
    project_root = Path(project_root).resolve()
    run_root = Path(run_root).resolve()
    if not run_root.is_relative_to(project_root / "tasks"):
        raise ValueError("current task pointer escapes project storage")
    with _project_lock():
        pointer_path = project_root / "current.json"
        if only_if_absent and pointer_path.exists():
            try:
                existing = json.loads(pointer_path.read_text())
                if not isinstance(existing, dict):
                    return False
                metadata = json.loads((project_root / "project.json").read_text())
                if existing.get("project_id") != metadata.get("project_id"):
                    return False
                current = Path(existing.get("run", ""))
                if current.is_absolute() or ".." in current.parts:
                    return False
                if (project_root / current).resolve() != run_root:
                    return False
                return True
            except (OSError, ValueError, TypeError):
                return False
        metadata = json.loads((project_root / "project.json").read_text())
        pointer = {
            "project_id": metadata["project_id"],
            "task_slug": slug(task_slug),
            "run": str(run_root.relative_to(project_root)),
            "updated_at": time.time(),
        }
        temp = project_root / ("current." + uuid.uuid4().hex + ".tmp")
        temp.write_text(json.dumps(pointer, ensure_ascii=False, indent=2) + "\n")
        temp.replace(pointer_path)
        return True


def get_current(project_root: Path) -> Path | None:
    pointer = Path(project_root) / "current.json"
    if not pointer.is_file():
        return None
    value = json.loads(pointer.read_text())
    if isinstance(value, str):  # Previous layout stored only the run directory name.
        candidate = Path(project_root) / value
    else:
        metadata = json.loads((Path(project_root) / "project.json").read_text())
        if value.get("project_id") != metadata.get("project_id"):
            raise ValueError("current task pointer project identity mismatch")
        relative = Path(value["run"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("unsafe current task pointer")
        candidate = Path(project_root) / relative
    resolved = candidate.resolve()
    if not resolved.is_relative_to(Path(project_root).resolve()) or not internal_path(resolved, "state.json").is_file():
        raise ValueError("current task pointer target is missing or outside project")
    return resolved


def iter_run_roots(projects: Path | None = None, include_legacy: bool = True):
    roots = []
    for base in [Path(projects or PROJECTS)]:
        if base.is_dir():
            for state in base.glob("*/tasks/*/*/.internal/state.json"):
                run = state.parent
                run = run.parent
                if not run.is_symlink() and run.resolve().is_relative_to(base.resolve()):
                    roots.append(run)
            for state in base.glob("*/tasks/*/*/state.json"):
                run = state.parent
                if not run.is_symlink() and run.resolve().is_relative_to(base.resolve()):
                    roots.append(run)
            # Transitional runs directly under old hash-named project directories.
            for state in base.glob("*/*/state.json"):
                run = state.parent
                if not run.is_symlink() and run.resolve().is_relative_to(base.resolve()):
                    roots.append(run)
    if include_legacy and LEGACY_PROJECTS.is_dir():
        for state in LEGACY_PROJECTS.glob("*/*/state.json"):
            run = state.parent
            if not run.is_symlink() and run.resolve().is_relative_to(LEGACY_PROJECTS.resolve()):
                roots.append(run)
    return sorted(set(roots))
