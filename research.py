"""Durable research control plane. No domain metric is built into this module."""

import contextlib
import fcntl
import fnmatch
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import uuid

import analysis_engine
import protocol
import paths

MEMORY = (
    "hypotheses.json",
    "experiment_registry.json",
    "findings.md",
    "failed_approaches.md",
    "unresolved_questions.md",
    "next_decisions.md",
)
VERSIONED_UPDATES = set(MEMORY) - {"experiment_registry.json"} | {
    "completion_evidence.json",
    "analysis_report.md",
    "ablation_report.md",
    "hypothesis_report.md",
    "failure_report.md",
    "public_artifacts.json",
}
VERSIONED_JSON = {
    name for name in VERSIONED_UPDATES if name.endswith(".json")
}
CHECKS = (
    "matrix",
    "evaluation",
    "ablation",
    "failure_analysis",
    "hypothesis_testing",
    "final_report",
    "export",
)
BLOCKED = {
    ".git",
    ".venv",
    "__pycache__",
    "data",
    "datasets",
    "dataset",
    "weights",
    "checkpoints",
    "checkpoint",
    "outputs",
    "results",
    "cache",
    "caches",
    "reference",
    "references",
    "codex-lab",
}
CODE = {
    ".py",
    ".sh",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".cfg",
    ".ini",
    ".md",
    ".txt",
    ".c",
    ".cpp",
    ".h",
    ".cu",
    ".js",
    ".ts",
    ".lock",
}
RESOURCE_DENY_SUFFIXES = {".pt", ".pth", ".ckpt", ".safetensors", ".nii", ".dcm", ".h5", ".npy", ".npz"}
SENSITIVE_EXPORT = re.compile(
    r"(?:patient|subject|case)[_-]?(?:id|identifier)?\s*[:=,]\s*[A-Za-z0-9_-]+",
    re.I,
)


def read(p, default=None):
    p = paths.map_internal_file(Path(p))
    memory_root = p.parent.parent if p.parent.name == ".internal" else p.parent
    if p.name in VERSIONED_JSON and (memory_root / ".internal/memory/current").is_symlink():
        value = update_value(memory_root, p.name, default)
        return value
    return json.loads(p.read_text()) if p.exists() else default


def write(p, value):
    p = paths.map_internal_file(Path(p))
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=p.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, p)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextlib.contextmanager
def lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with paths.internal_path(root, ".research.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def slug(value):
    value = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
    if not value:
        raise ValueError("empty project/task slug")
    return value[:63]


def display_experiment_name(spec):
    explicit = spec.get("display_name")
    if isinstance(explicit, str) and explicit.strip():
        label = explicit.strip()
    else:
        label = f"{spec.get('method', 'method')} / {spec.get('variant', 'variant')} / seed {spec.get('seed', '?')}"
    return slug(label)


def filehash(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def memory(root):
    root = Path(root)
    current = root / ".internal/memory/current"
    if current.is_symlink():
        values = memory_values(root)
        rendered = {}
        for name in MEMORY:
            if name in values:
                value = values[name]
                rendered[name] = (
                    json.dumps(value, ensure_ascii=False, indent=2)
                    if name.endswith(".json")
                    else value
                )
            else:
                rendered[name] = ""
        return rendered
    for name in MEMORY:
        p = paths.internal_path(root, name)
        if not p.exists():
            if name.endswith(".json"):
                write(p, {})
            else:
                p.write_text("# " + name[:-3] + "\n")
    return {name: paths.internal_path(root, name).read_text() for name in MEMORY}


def _memory_directory(root):
    return Path(root) / ".internal" / "memory"


def _version_chain(root):
    current = _memory_directory(root) / "current"
    if not current.is_symlink():
        return []
    versions = _memory_directory(root) / "versions"
    version_id = current.resolve().name
    seen = set()
    chain = []
    while version_id:
        if version_id in seen:
            raise ValueError("research memory version chain contains a cycle")
        seen.add(version_id)
        directory = versions / version_id
        record = read(directory / "record.json", {})
        changes = read(directory / "updates.json", {})
        if not isinstance(record, dict) or not isinstance(changes, dict):
            raise ValueError("invalid immutable research memory record")
        chain.append((version_id, record, changes))
        version_id = record.get("parent")
    return list(reversed(chain))


def memory_values(root):
    root = Path(root)
    chain = _version_chain(root)
    if chain:
        values = {}
        for _, _, changes in chain:
            values.update(changes)
        return values
    values = {}
    for name in VERSIONED_UPDATES:
        path = paths.internal_path(root, name)
        if not path.is_file():
            continue
        if name.endswith(".json"):
            try:
                values[name] = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
        else:
            values[name] = path.read_text(errors="replace")
    return values


def update_value(root, name, default=None):
    return memory_values(root).get(name, default)


def _commit_memory(root, changes):
    root = Path(root)
    directory = _memory_directory(root)
    versions = directory / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    chain = _version_chain(root)
    previous = chain[-1][0] if chain else None
    version_id = uuid.uuid4().hex
    staging = Path(tempfile.mkdtemp(prefix="pending-", dir=versions))
    try:
        (staging / "updates.json").write_text(
            json.dumps(changes, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        )
        (staging / "record.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "id": version_id,
                    "parent": previous,
                    "committed_at": time.time(),
                    "changed_fields": sorted(changes),
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n"
        )
        (staging / "updates.json").chmod(0o444)
        (staging / "record.json").chmod(0o444)
        target = versions / version_id
        os.replace(staging, target)
        target.chmod(0o555)
        temp_link = directory / ("current." + uuid.uuid4().hex)
        os.symlink(str(Path("versions") / version_id), temp_link)
        os.replace(temp_link, directory / "current")
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def initialize_memory(root):
    root = Path(root)
    if (_memory_directory(root) / "current").is_symlink():
        return memory(root)
    memory(root)  # Keep and read any legacy-format material without deleting it.
    initial = {}
    for name in VERSIONED_UPDATES:
        path = paths.internal_path(root, name)
        if not path.is_file():
            continue
        try:
            initial[name] = json.loads(path.read_text()) if name.endswith(".json") else path.read_text()
        except ValueError:
            initial[name] = {}
    _commit_memory(root, initial)
    return memory(root)


def memory_history(root):
    return [
        {"id": version_id, **record}
        for version_id, record, _ in _version_chain(root)
    ]


class Snapshots:
    """Content-addressed source manifests; never mutate user's Git index or checkout.

    Copies only allowlisted small code files once per revision. Dirty/untracked
    source bytes are part of the revision. Symlinks fail closed.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def referenced_files(project):
        """Return safe, explicit task.md file references as reference-only inputs."""
        project = Path(project).resolve()
        task = project / "task.md"
        if not task.is_file() or task.is_symlink():
            return []
        text = task.read_text(errors="replace")
        candidates = [value for pair in re.findall(r"`([^`]+)`|\[[^\]]+\]\(([^)]+)\)", text) for value in pair if value]
        suffixes = CODE | {".csv", ".tsv", ".jsonl", ".log", ".rst", ".xml"}
        candidates.extend(
            re.findall(
                r"(?<![\w/.-])([\w\u4e00-\u9fff.-]+(?:/[\w\u4e00-\u9fff.-]+)*\.(?:"
                + "|".join(re.escape(suffix[1:]) for suffix in sorted(suffixes))
                + r"))(?![\w.-])",
                text,
                flags=re.IGNORECASE,
            )
        )
        references = set()
        for candidate in candidates:
            raw = candidate.strip().split("#", 1)[0]
            path = Path(raw)
            if (
                not raw
                or path.is_absolute()
                or ".." in path.parts
                or path.suffix.lower() not in suffixes
                or any(part.lower() in BLOCKED for part in path.parts)
            ):
                continue
            source = project / path
            cursor = project
            traverses_symlink = False
            for part in path.parts:
                cursor = cursor / part
                traverses_symlink = traverses_symlink or cursor.is_symlink()
            if (
                source.is_file()
                and not traverses_symlink
                and source.resolve().is_relative_to(project)
            ):
                references.add(path.as_posix())
        return sorted(references)

    def acquire(self, project, owner, config):
        started = time.monotonic()
        project = Path(project).resolve()
        entries = {}
        excludes = config.get("exclude", []) + config.get("snapshot_exclude", [])
        for base, dirs, files in os.walk(project, followlinks=False):
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in BLOCKED
                and not d.startswith(".")
                and not any(fnmatch.fnmatch(d, x) for x in excludes)
                and not (Path(base) / d).is_symlink()
                and not (Path(base) / d).resolve().is_relative_to(self.root.resolve())
            )
            for name in sorted(files):
                p = Path(base) / name
                rel = p.relative_to(project).as_posix()
                if (
                    p.suffix not in CODE
                    or name.startswith(".")
                    or any(
                        fnmatch.fnmatch(rel, x) or fnmatch.fnmatch(name, x)
                        for x in excludes
                    )
                ):
                    continue
                if p.is_symlink():
                    raise ValueError(
                        "source symlink requires explicit materialization: " + rel
                    )
                if p.stat().st_size > config.get("max_code_file_bytes", 2 * 1024**2):
                    raise ValueError("oversized code file: " + rel)
                entries[rel] = [filehash(p), bool(p.stat().st_mode & 0o111)]
        historical_references = self.referenced_files(project)
        for rel in historical_references:
            p = project / rel
            if p.stat().st_size > config.get("max_code_file_bytes", 2 * 1024**2):
                raise ValueError("oversized historical reference: " + rel)
            entries[rel] = [filehash(p), bool(p.stat().st_mode & 0o111)]
        # Explicit project resources may extend the suffix allowlist, but never
        # the trust boundary or the dataset/checkpoint exclusions.
        for item in config.get("snapshot_include", []):
            item = {"path": item} if isinstance(item, str) else item
            rel_root = item["path"]
            source_root = project / rel_root
            candidate = source_root.resolve()
            if (
                Path(rel_root).is_absolute()
                or not candidate.is_relative_to(project)
                or ".." in Path(rel_root).parts
                or any(part.lower() in BLOCKED for part in Path(rel_root).parts)
                or source_root.is_symlink()
            ):
                raise ValueError("unsafe snapshot_include: " + rel_root)
            sources = [candidate] if candidate.is_file() else [
                p for p in candidate.rglob("*") if p.is_file()
            ]
            if not sources:
                raise ValueError("snapshot_include missing or empty: " + rel_root)
            maximum = item.get("max_bytes", config.get("max_code_file_bytes", 2 * 1024**2))
            for p in sources:
                rel = p.relative_to(project).as_posix()
                if (
                    p.is_symlink()
                    or not p.resolve().is_relative_to(project)
                    or any(part.lower() in BLOCKED for part in p.relative_to(project).parts)
                    or p.suffix.lower() in RESOURCE_DENY_SUFFIXES
                ):
                    raise ValueError("unsafe snapshot resource: " + rel)
                if p.stat().st_size > maximum:
                    raise ValueError("snapshot resource exceeds its approved max_bytes: " + rel)
                entries[rel] = [filehash(p), bool(p.stat().st_mode & 0o111)]
        revision = digest({"files": entries, "historical_references": historical_references})
        with lock(self.root):
            db = read(self.root / "index.json", {})
            target = self.root / revision
            size = sum((project / p).stat().st_size for p in entries)
            if (
                shutil.disk_usage(self.root).free
                < config.get("min_free_gib", 1) * 1024**3 + size
            ):
                raise OSError("low_disk: snapshot safely paused")
            reused = revision in db
            if not reused:
                tmp = Path(tempfile.mkdtemp(prefix="building-", dir=self.root))
                try:
                    for rel, (sha, executable) in entries.items():
                        dst = tmp / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(project / rel, dst)
                        if filehash(dst) != sha:
                            raise ValueError("source changed during snapshot")
                        dst.chmod(0o555 if executable else 0o444)
                    write(
                        tmp / "manifest.json",
                        {
                            "revision": revision,
                            "files": entries,
                            "historical_references": historical_references,
                        },
                    )
                    (tmp / "manifest.json").chmod(0o444)
                    for base, dirs, files in os.walk(tmp, topdown=False):
                        Path(base).chmod(0o555)
                    tmp.rename(target)
                except BaseException:
                    self._remove(tmp)
                    raise
                db[revision] = {"owners": [], "bytes": size, "rebuildable": False}
            # Historical source is not reconstructible from a later mutable checkout.
            # GC is opt-in only after an independent immutable archive is verified.
            if owner not in db[revision]["owners"]:
                db[revision]["owners"].append(owner)
            write(self.root / "index.json", db)
            with (self.root / "measurements.jsonl").open("a") as f:
                f.write(
                    json.dumps(
                        {
                            "revision": revision,
                            "reused": reused,
                            "count": len(db),
                            "disk_bytes": sum(v["bytes"] for v in db.values()),
                            "copied_bytes": 0 if reused else size,
                            "seconds": time.monotonic() - started,
                        }
                    )
                    + "\n"
                )
        return target, revision

    def release(self, revision, owner):
        with lock(self.root):
            db = read(self.root / "index.json", {})
            db[revision]["owners"] = [x for x in db[revision]["owners"] if x != owner]
            write(self.root / "index.json", db)

    @staticmethod
    def _remove(path):
        for base, dirs, files in os.walk(path):
            Path(base).chmod(0o755)
        shutil.rmtree(path)

    def collect(self):
        if self.root.is_symlink():
            return []
        with lock(self.root):
            index = self.root / "index.json"
            if index.is_symlink():
                return []
            db = read(index, {})
            removed = []
            boundary = self.root.resolve()
            for rev, value in list(db.items()):
                archive = Path(value.get("archive", "/nonexistent"))
                if value["owners"] or not value["rebuildable"] or not archive.is_file():
                    continue
                if filehash(archive) != value.get("archive_hash"):
                    continue
                target = self.root / rev
                if (
                    not re.fullmatch("[a-f0-9]{64}", rev)
                    or target.is_symlink()
                    or target.parent.resolve() != boundary
                    or not target.is_dir()
                ):
                    continue
                self._remove(target)
                del db[rev]
                removed.append(rev)
            write(index, db)
            return removed


class Registry:
    def __init__(self, root):
        self.root = Path(root)
        memory(self.root)

    def attempt(self, spec, revision, owner, *, output_root=None, artifact_root=None):
        for key in (
            "method",
            "variant",
            "seed",
            "hypothesis_id",
            "dataset_split_hash",
            "initialization_hash",
        ):
            if key not in spec:
                raise ValueError("missing experiment field: " + key)
        eid = f"{spec['method']}_{spec['variant']}_seed{spec['seed']}"
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", eid):
            raise ValueError("unsafe experiment ID")
        with lock(self.root):
            p = paths.internal_path(self.root, "experiment_registry.json")
            db = read(p, {})
            config = read(paths.internal_path(self.root, "config.json"), {})
            project_slug = config.get("project_slug", "project")
            task_slug = config.get("task_slug", "research")
            project_id = digest(str(Path(config.get("project", ".")).resolve()))[:16]
            identity = {
                key: spec[key]
                for key in (
                    "method", "variant", "seed", "hypothesis_id", "params",
                    "dataset_split_hash", "initialization_hash", "cache_dependencies",
                    "supplemental", "analyzer", "domain_analyzer",
                )
                if key in spec
            }
            identity["code_revision"] = revision
            display = display_experiment_name(spec)
            if eid in db and db[eid]["identity"] != identity:
                raise ValueError("experiment identity collision; use a new variant")
            row = db.setdefault(
                eid,
                dict(
                    experiment_id=eid,
                    display_name=display,
                    display_names=[display],
                    project_slug=project_slug,
                    project_id=project_id,
                    task_slug=task_slug,
                    method=spec["method"],
                    hypothesis_id=spec["hypothesis_id"],
                    params=spec.get("params", {}),
                    seed=spec["seed"],
                    code_revision=revision,
                    dataset_split_hash=spec["dataset_split_hash"],
                    initialization_hash=spec["initialization_hash"],
                    cache_dependencies=spec.get("cache_dependencies", []),
                    attempts=[],
                    status="pending",
                    result_directory=str(
                        self.root / "reports" / "experiments" / display
                        if paths.is_new_run(self.root)
                        else self.root / project_slug / task_slug / eid
                    ),
                    metrics={},
                    identity=identity,
                    identity_hash=digest(identity),
                ),
            )
            for previous in row["attempts"]:
                if previous["owner"] == owner:
                    return eid, previous["attempt"]
            if row["status"] in ("running", "succeeded"):
                raise ValueError("experiment already active or successful")
            if display not in row.setdefault("display_names", []):
                row["display_names"].append(display)
            row["display_name"] = display
            n = len(row["attempts"]) + 1
            attempt = {
                "attempt": n,
                "owner": owner,
                "status": "running",
                "display_name": display,
            }
            identity_suffix = row["identity_hash"][:16]
            readable = slug(display)[:48].rstrip("-") or "experiment"
            directory_name = f"{readable}--{identity_suffix}"
            attempt_name = f"attempt-{n:03d}"
            output_root = Path(output_root) if output_root is not None else self.root / "experiments"
            artifact_root = Path(artifact_root) if artifact_root is not None else self.root / "reports" / "experiments"
            attempt["output_directory"] = str(output_root / directory_name / attempt_name)
            attempt["artifact_directory"] = str(artifact_root / directory_name / attempt_name)
            row["attempts"].append(attempt)
            row["attempts"][-1]["started_at"] = time.time()
            row["status"] = "running"
            write(p, db)
        return eid, n

    def restore_attempt_paths(self, eid, attempt, owner, output_directory, artifact_directory):
        """Persist verified paths when replaying a dispatch made by an older Agent."""
        with lock(self.root):
            p = paths.internal_path(self.root, "experiment_registry.json")
            db = read(p, {})
            row = db.get(eid)
            if not isinstance(row, dict):
                raise ValueError(f"dispatch registry entry is missing: {eid}")
            records = row.get("attempts", [])
            if not isinstance(records, list) or attempt < 1 or attempt > len(records):
                raise ValueError(f"dispatch attempt is missing: {eid} attempt-{attempt}")
            record = records[attempt - 1]
            if record.get("attempt") != attempt or record.get("owner") != owner:
                raise ValueError(f"dispatch attempt ownership conflict: {eid} attempt-{attempt}")
            changed = False
            for field, value in (
                ("output_directory", output_directory),
                ("artifact_directory", artifact_directory),
            ):
                existing = record.get(field)
                if existing and not isinstance(existing, str):
                    raise ValueError(f"dispatch {field} is invalid for {eid} attempt-{attempt}")
                existing_path = Path(existing) if existing else None
                if existing_path is not None and not existing_path.is_absolute():
                    existing_path = self.root / existing_path
                if existing_path is not None and existing_path.resolve(strict=False) != Path(value).resolve(strict=False):
                    raise ValueError(f"dispatch {field} ownership conflict for {eid} attempt-{attempt}")
                if not existing:
                    record[field] = str(value)
                    changed = True
            if changed:
                write(p, db)
            return dict(record)

    def finish(self, eid, attempt, result):
        with lock(self.root):
            p = paths.internal_path(self.root, "experiment_registry.json")
            db = read(p, {})
            row = db[eid]
            a = row["attempts"][attempt - 1]
            a.update(
                status="failed" if result.get("error") else "succeeded", result=result
            )
            a["finished_at"] = time.time()
            a["duration_seconds"] = max(
                0, a["finished_at"] - a.get("started_at", a["finished_at"])
            )
            row.update(status=a["status"], metrics=result.get("validation", {}))
            write(p, db)


def validate_cache_dependency(dependency, spec):
    """Check and normalize one dependency without acquiring an owner reference."""
    binding = _cache_manifest_binding(spec)
    manifest_entries = _read_cache_binding_manifest(binding) if binding is not None else None
    return _normalize_cache_dependency(dependency, spec, manifest_entries)


def validate_cache_dependencies(dependencies, spec):
    """Validate a complete dependency list and normalize pinned manifest entries."""
    if not isinstance(dependencies, list):
        raise ValueError("cache_dependencies must be an array of dependency objects")
    binding = _cache_manifest_binding(spec)
    if binding is None:
        return [validate_cache_dependency(dependency, spec) for dependency in dependencies]

    manifest_entries = _read_cache_binding_manifest(binding)
    normalized = []
    matched = set()
    for dependency in dependencies:
        entry_index, canonical = _normalize_cache_dependency(
            dependency, spec, manifest_entries, return_entry_index=True
        )
        if entry_index in matched:
            raise ValueError("duplicate cache dependency for pinned binding manifest entry")
        matched.add(entry_index)
        normalized.append(canonical)
    if matched != set(range(len(manifest_entries))):
        raise ValueError("cache dependency omitted from pinned binding manifest")
    return normalized


def _cache_manifest_binding(spec):
    params = spec.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("cache dependency params must be an object")
    if "cache_binding_manifest" not in params:
        return None
    binding = params["cache_binding_manifest"]
    if binding is None:
        raise ValueError("cache_binding_manifest cannot be null")
    return binding


def _canonical_cache_path(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cache missing path")
    try:
        return str(Path(value).expanduser().resolve(strict=False))
    except (OSError, RuntimeError) as exc:
        raise ValueError("invalid cache path") from exc


def _read_cache_binding_manifest(binding):
    if not isinstance(binding, dict) or set(binding) != {"path", "sha256"}:
        raise ValueError("cache_binding_manifest requires path and sha256")
    manifest_path = Path(binding["path"]) if isinstance(binding["path"], str) else None
    expected_hash = binding["sha256"]
    if (
        manifest_path is None
        or not manifest_path.is_absolute()
        or not isinstance(expected_hash, str)
        or not re.fullmatch(r"[a-f0-9]{64}", expected_hash)
    ):
        raise ValueError("cache binding manifest requires an absolute path and full SHA-256")
    content = manifest_path.read_bytes()
    if hashlib.sha256(content).hexdigest() != expected_hash:
        raise ValueError("cache binding manifest corrupt")
    try:
        manifest = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("cache binding manifest invalid") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("dependencies"), list):
        raise ValueError("cache binding manifest requires a dependencies array")

    required = {
        "checkpoint_hash", "dataset_split_hash", "method_config_hash", "sha256", "path"
    }
    entries = []
    for index, entry in enumerate(manifest["dependencies"]):
        if not isinstance(entry, dict) or set(entry) != required:
            raise ValueError(f"cache binding manifest dependency {index} has invalid fields")
        if any(not isinstance(entry[key], str) or not entry[key].strip() for key in required):
            raise ValueError(f"cache binding manifest dependency {index} has empty or invalid fields")
        if not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]):
            raise ValueError(f"cache binding manifest dependency {index} requires a full SHA-256")
        canonical = dict(entry)
        canonical["path"] = _canonical_cache_path(entry["path"])
        entries.append(canonical)
    return entries


def _normalize_cache_dependency(dependency, spec, manifest_entries, return_entry_index=False):
    """Use pinned manifest SHA values as authority, then verify disk content."""
    if not isinstance(dependency, dict):
        raise ValueError(
            "cache dependency must be an object with checkpoint_hash, "
            "dataset_split_hash, method_config_hash, sha256, and path; "
            f"got {type(dependency).__name__}: {dependency!r}"
        )
    for k in (
        "checkpoint_hash",
        "dataset_split_hash",
        "method_config_hash",
        "sha256",
        "path",
    ):
        if not dependency.get(k):
            raise ValueError("cache missing " + k)
    required = {
        "checkpoint_hash", "dataset_split_hash", "method_config_hash", "sha256", "path"
    }
    if set(dependency) != required:
        raise ValueError("cache dependency has invalid fields")

    entry_index = None
    canonical = dict(dependency)
    if manifest_entries is not None:
        path = _canonical_cache_path(dependency["path"])
        matches = [
            (index, entry)
            for index, entry in enumerate(manifest_entries)
            if path == entry["path"]
            and dependency["checkpoint_hash"] == entry["checkpoint_hash"]
            and dependency["dataset_split_hash"] == entry["dataset_split_hash"]
            and dependency["method_config_hash"] == entry["method_config_hash"]
        ]
        if not matches:
            raise ValueError("cache dependency absent from pinned binding manifest")
        if len(matches) != 1:
            raise ValueError("ambiguous cache dependency in pinned binding manifest")
        entry_index, entry = matches[0]
        canonical = dict(entry)
        expected_method_hash = entry["method_config_hash"]
    else:
        expected_method_hash = digest(spec.get("params", {}))

    if (
        canonical["checkpoint_hash"] != spec["initialization_hash"]
        or canonical["dataset_split_hash"] != spec["dataset_split_hash"]
        or canonical["method_config_hash"] != expected_method_hash
    ):
        raise ValueError("incompatible cache binding")
    if filehash(Path(canonical["path"])) != canonical["sha256"]:
        raise ValueError("cache corrupt")
    if return_entry_index:
        return entry_index, canonical
    return canonical


def cache_acquire(root, dependency, owner, spec):
    """Never delete shared cache/weights. Bind content and all semantic inputs."""
    dependency = validate_cache_dependency(dependency, spec)
    with lock(root):
        p = paths.internal_path(root, "cache_dependencies.json")
        db = read(p, {})
        row = db.setdefault(
            digest(dependency), {"dependency": dependency, "owners": []}
        )
        if owner not in row["owners"]:
            row["owners"].append(owner)
        write(p, db)


def analyze(output, spec, metric, direction, execution=None):
    p = output / "analysis.json"
    data = read(p, {})
    required = (
        "actual_config",
        "curve",
        "validation",
        "checkpoints",
        "sample_metrics",
        "actual_budget",
        "diagnostics",
    )
    missing = [k for k in required if k not in data]
    facts = []
    questions = []
    actual = data.get("actual_config", {})
    for key in ("method", "seed", "dataset_split_hash", "initialization_hash"):
        if actual.get(key) != spec.get(key):
            questions.append("configuration mismatch: " + key)
    for key in ("learning_rate", "training_budget"):
        if actual.get(key) != spec.get("params", {}).get(key):
            questions.append("configuration mismatch: " + key)
    curve = data.get("curve", [])
    if curve:
        write(output / "curve.json", curve)
    if curve:
        steps = [r["step"] for r in curve]
        if steps != sorted(set(steps)) or any(metric not in r for r in curve):
            raise ValueError("invalid full curve")
        select = max if direction == "max" else min
        post = select((r[metric] for r in curve[1:]), default=None)
        initial = curve[0][metric]
        if post is not None and (
            post <= initial if direction == "max" else post >= initial
        ):
            facts.append("post-initialization training brought no gain")
    else:
        post = None
        questions.append("full training curve missing")
    diag = data.get("diagnostics", {})
    if diag.get("loss", 0) > 0 and diag.get("gradient_norm", 1) < 1e-10:
        facts.append("nonzero loss with near-zero gradient")
    budget = data.get("actual_budget", {})
    try:
        optimizer_steps = int(budget.get("optimizer_steps", 0))
    except (TypeError, ValueError):
        optimizer_steps = 0
    if optimizer_steps < spec.get("params", {}).get("training_budget", 0):
        questions.append("effective optimizer steps below planned budget")
    execution_evidence = None
    if execution is not None:
        stages = execution.get("stages", [])
        codes = execution.get("codes", {})
        curve_has_update = any(
            isinstance(row.get("step"), (int, float)) and row["step"] > 0
            for row in curve
        )
        training_ok = "train" in stages and codes.get("train") == 0
        update_ok = optimizer_steps > 0 and curve_has_update
        validation_path = Path(execution.get("validation_path", "/nonexistent"))
        evaluation_ok = (
            "evaluate" in stages
            and codes.get("evaluate") == 0
            and execution.get("validation") is not None
            and validation_path.is_file()
            and validation_path.stat().st_size > 0
        )
        execution_evidence = {
            "formal_training_completed": training_ok,
            "optimizer_updates": optimizer_steps,
            "optimizer_update_evidenced": update_ok,
            "independent_evaluation_completed": evaluation_ok,
            "stage_codes": codes,
            "stages": stages,
            "validation_path": str(validation_path),
            "validation": execution.get("validation"),
        }
        if not training_ok:
            questions.append("formal training stage did not complete successfully")
        if not update_ok:
            questions.append("no real optimizer update was evidenced")
        if not evaluation_ok:
            questions.append("independent evaluation evidence is missing")
        evidence_file = output / "execution_evidence.json"
        execution_evidence["evidence_file"] = str(evidence_file)
        write(evidence_file, execution_evidence)
    for flag in (
        "supervision_not_increased",
        "unexpected_gradient_reweighting",
        "foreground_expansion",
        "wrong_split",
        "same_prediction_hash_across_methods",
        "high_quality_branch_degraded",
        "effective_supervision_unchanged",
        "actual_optimizer_steps_below_budget",
    ):
        if diag.get(flag):
            facts.append(flag)
    result = dict(
        missing=missing,
        facts=facts,
        unresolved=questions,
        post_initialization_peak=post,
        evidence="analysis.json",
        causal_claims=[],
        hypothesis_status="unverified",
        data=data,
        execution_evidence=execution_evidence,
    )
    result["summary"] = analysis_engine.summarize(data, spec, metric, direction)
    adapter = spec.get("analyzer") or spec.get("domain_analyzer")
    if adapter:
        if adapter != "segmentation":
            raise ValueError("unknown domain analyzer: " + adapter)
        from analyzers.segmentation import analyze as segmentation_analyze

        result["domain_analysis"] = segmentation_analyze(data)
        for fact in result["domain_analysis"].get("facts", []):
            if fact not in result["facts"]:
                result["facts"].append(fact)
    write(output / "analysis_review.json", result)
    return result


def export(output, destination, spec, revision):
    """Fixed whitelist; reject symlinks and oversize files. No recursive export."""
    destination.mkdir(parents=True, exist_ok=True)
    allowed = (
        "validation.json",
        "metrics.csv",
        "curve.csv",
        "curve.json",
        "diagnostics.json",
        "ablation.json",
        "analysis_review.json",
        "analysis_report.md",
        "figure.png",
        "figure.svg",
    )
    manifest = {}
    for name in allowed:
        src = output / name
        if not src.exists():
            continue
        if name in (
            "metrics.csv",
            "curve.csv",
            "diagnostics.json",
            "ablation.json",
            "analysis_report.md",
            "figure.png",
            "figure.svg",
        ):
            approval = read(output / "public_artifacts.json", {})
            if approval.get(name) != {
                "aggregate_only": True,
                "contains_sensitive_data": False,
            }:
                continue
        if src.is_symlink() or src.stat().st_size > 10 * 1024**2:
            raise ValueError("unsafe export: " + name)
        if src.resolve().parent != output.resolve():
            raise ValueError("export path escapes experiment output: " + name)
        review_value = None
        if name == "analysis_review.json":
            review_value = read(src)
            review_value.pop("data", None)
            proof = review_value.get("execution_evidence")
            if isinstance(proof, dict):
                proof.pop("validation_path", None)
                proof.pop("evidence_file", None)
        if src.suffix.lower() in (".json", ".csv", ".md", ".svg"):
            text = (
                json.dumps(review_value, ensure_ascii=False)
                if review_value is not None
                else src.read_text(errors="replace")
            )
            if SENSITIVE_EXPORT.search(text):
                raise ValueError("possible undeclared subject identifier: " + name)
            if re.search(r"/(?:home|mnt|scratch|tmp|data)/[^\s\"']+", text):
                raise ValueError("sensitive or machine-local path in export: " + name)
        # Review contains raw sample diagnostics and local evidence paths; export only a safe aggregate projection.
        if name == "analysis_review.json":
            write(destination / name, review_value)
        elif name == "validation.json":
            payload = read(src)
            summary = payload.get("summary", payload) if isinstance(payload, dict) else None
            if not isinstance(summary, dict):
                raise ValueError("aggregate numeric metrics required")
            metrics = {
                str(key): value
                for key, value in summary.items()
                if isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            }
            for key in ("best_iteration", "best_validation_dice"):
                value = payload.get(key) if isinstance(payload, dict) else None
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    metrics[key] = value
            if not metrics:
                raise ValueError("aggregate numeric metrics required")
            write(destination / name, metrics)
        else:
            shutil.copyfile(src, destination / name)
        manifest[name] = filehash(destination / name)
    def public(value, key=""):
        if any(word in key.lower() for word in ("password", "token", "secret", "private")):
            return "[REDACTED]"
        if isinstance(value, dict):
            return {k: public(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [public(v, key) for v in value]
        if isinstance(value, str) and (value.startswith("/") or value.startswith("~")):
            return {"redacted_path": True, "sha256": hashlib.sha256(value.encode()).hexdigest()}
        return value

    analysis = read(output / "analysis.json", {})
    write(
        destination / "experiment_config.json",
        {"planned": public(spec), "actual": public(analysis.get("actual_config", {}))},
    )
    write(destination / "code_revision.json", {"revision": revision})
    checkpoints = analysis.get("checkpoints", {})
    if isinstance(checkpoints, list):
        normalized = {}
        for index, value in enumerate(checkpoints):
            if not isinstance(value, dict):
                continue
            basename = Path(str(value.get("path", ""))).name
            if basename in ("best.ckpt", "latest.ckpt"):
                normalized[basename.removesuffix(".ckpt")] = value
            else:
                normalized[f"checkpoint_{index}"] = value
        checkpoints = normalized
    if not isinstance(checkpoints, dict):
        checkpoints = {}
    checked_locations = {}
    for name, value in checkpoints.items():
        if not isinstance(value, dict) or "path" not in value or "sha256" not in value:
            continue
        checkpoint = Path(value["path"])
        if not checkpoint.is_file() or checkpoint.is_symlink():
            raise ValueError("checkpoint path missing or unsafe: " + name)
        actual_hash = filehash(checkpoint)
        if actual_hash != value["sha256"]:
            raise ValueError("checkpoint hash mismatch: " + name)
        checked_locations[name] = {"path": str(checkpoint.resolve()), "sha256": actual_hash}
    write(
        destination / "weight_locations.json",
        checked_locations,
    )
    for name in (
        "experiment_config.json",
        "code_revision.json",
        "weight_locations.json",
    ):
        manifest[name] = filehash(destination / name)
    write(destination / "export_manifest.json", manifest)
    return manifest


def contract(root, config):
    db = read(paths.internal_path(root, "experiment_registry.json"), {})
    evidence = read(paths.internal_path(root, "completion_evidence.json"), {})
    missing = []
    verified_training = False
    matrix = config.get("experiment_matrix", [])
    if not matrix or any(
        e not in db or db[e]["status"] not in ("succeeded", "failed") for e in matrix
    ):
        missing.append("matrix")
    hypotheses = read(paths.internal_path(root, "hypotheses.json"), {})
    if config.get("task_type", "research") == "research":
        wanted = {row["hypothesis_id"] for row in db.values()}
        if not wanted:
            missing.append("hypothesis_testing")
        for hid in wanted:
            h = hypotheses.get(hid, {})
            if h.get("status") not in (
                "supported",
                "not_supported",
                "inconclusive",
            ) or not h.get("evidence"):
                missing.append("hypothesis:" + hid)
            for ref in h.get("evidence", []):
                if (
                    not isinstance(ref, str)
                    or not (root / ref).resolve().is_relative_to(root.resolve())
                    or not (root / ref).is_file()
                ):
                    missing.append("hypothesis_evidence:" + hid)
    report_files = {
        "final_report": "analysis_report.md",
        "ablation": "ablation_report.md",
        "failure_analysis": "failure_report.md",
        "hypothesis_testing": "hypothesis_report.md",
    }
    export_manifest = read(Path(root) / "reports" / "export_manifest.json", {}) or {}
    has_versioned_memory = (Path(root) / ".internal" / "memory" / "current").is_symlink()
    for check, name in report_files.items():
        content = update_value(root, name, "")
        if not has_versioned_memory and (not isinstance(content, str) or not content.strip()):
            legacy = paths.internal_path(root, name)
            content = legacy.read_text(errors="replace") if legacy.is_file() else ""
        normalized = content.strip().lower()
        words = re.findall(r"[\w-]+", normalized)
        if len(content.strip()) < 100 or len(set(words)) < 8 or normalized in ("todo", "tbd", "n/a"):
            missing.append(check)
        published = next((path for path in (
            Path(root) / "reports" / name,
            Path(root) / "artifacts" / "reports" / name,
        ) if path.is_file() and not path.is_symlink()), None)
        published_ok = False
        if published is not None:
            published_text = published.read_text(errors="replace")
            published_words = set(re.findall(r"[\w-]+", published_text.strip().lower()))
            published_ok = (
                len(published_text.strip()) >= 100
                and len(published_words) >= 8
                and published_text.strip().lower() not in ("todo", "tbd", "n/a")
                and published_text == content
                and (published == Path(root) / "artifacts" / "reports" / name
                     or export_manifest.get(name) == filehash(published))
            )
        if not published_ok:
            missing.append("export:" + check)
    for check in CHECKS[1:]:
        refs = evidence.get(check, [])
        if not refs or not all(
            isinstance(r, str)
            and (root / r).resolve().is_relative_to(root.resolve())
            and (root / r).is_file()
            and (root / r).stat().st_size
            for r in refs
        ):
            missing.append(check)
    for row in db.values():
        for attempt in row["attempts"]:
            if attempt["status"] in ("succeeded", "failed"):
                if attempt.get("artifact_directory"):
                    candidates = (Path(attempt["artifact_directory"]),)
                else:
                    base = Path(row["result_directory"])
                    candidates = (
                        base / f"attempt-{attempt['attempt']:03d}",
                        base / f"attempt-{attempt['attempt']}",
                    )
                if not any((dest / "export_manifest.json").is_file() for dest in candidates):
                    missing.append("export:" + row["experiment_id"])
        if row["status"] == "running":
            missing.append(row["experiment_id"] + ":running")
        if row["status"] == "succeeded":
            review = row["attempts"][-1]["result"].get("research_review", {})
            if review.get("missing", ["analysis"]) or review.get("unresolved"):
                missing.append(row["experiment_id"] + ":analysis")
        for attempt in row["attempts"]:
            if attempt.get("status") != "succeeded":
                continue
            proof = attempt.get("result", {}).get("research_review", {}).get("execution_evidence") or {}
            validation_path = Path(proof.get("validation_path", "/nonexistent"))
            evidence_file = Path(proof.get("evidence_file", "/nonexistent"))
            try:
                validation_path.resolve(strict=True).relative_to(root.resolve())
                evidence_file.resolve(strict=True).relative_to(root.resolve())
                validation_exists = validation_path.is_file() and validation_path.stat().st_size > 0
                saved_proof = read(evidence_file, {})
                evidence_exists = (
                    evidence_file.is_file()
                    and evidence_file.stat().st_size > 0
                    and saved_proof.get("optimizer_updates") == proof.get("optimizer_updates")
                    and saved_proof.get("stage_codes") == proof.get("stage_codes")
                )
            except (OSError, ValueError):
                validation_exists = False
                evidence_exists = False
            if (
                proof.get("formal_training_completed") is True
                and proof.get("optimizer_update_evidenced") is True
                and proof.get("optimizer_updates", 0) > 0
                and proof.get("independent_evaluation_completed") is True
                and validation_exists
                and evidence_exists
            ):
                verified_training = True
    if not verified_training:
        missing.append("training_execution")
    return sorted(set(missing))


def supplement(root, plan, owner=None):
    required = (
        "question",
        "observations",
        "hypothesis",
        "variables",
        "control",
        "criterion",
        "budget",
        "completion_impact",
        "round",
    )
    if any(not plan.get(k) for k in required):
        raise ValueError("incomplete diagnostic plan")
    if not isinstance(plan["budget"], (int, float)) or plan["budget"] <= 0:
        raise ValueError("positive compute budget required")
    if plan.get("selection_split") != "validation":
        raise ValueError("test-guided adaptation forbidden")
    with lock(root):
        p = paths.internal_path(root, "supplemental_plans.json")
        plans = read(p, [])
        if owner and any(x.get("owner") == owner for x in plans):
            return
        if owner:
            plan = dict(plan, owner=owner)
        if len(plans) >= 6 or len({x["round"] for x in plans} | {plan["round"]}) > 3:
            raise ValueError("diagnostic budget exhausted")
        plans.append(plan)
        write(p, plans)


def _best_checkpoint_hash(review):
    if not isinstance(review, dict):
        return None
    data = review.get("data", {})
    if not isinstance(data, dict):
        return None
    checkpoints = data.get("checkpoints", {})
    if isinstance(checkpoints, list):
        best = next(
            (item for item in checkpoints
             if isinstance(item, dict) and Path(str(item.get("path", ""))).name == "best.ckpt"),
            None,
        )
    elif isinstance(checkpoints, dict):
        best = checkpoints.get("best")
    else:
        best = None
    return best.get("sha256") if isinstance(best, dict) else None


def report(root, config):
    db = read(paths.internal_path(root, "experiment_registry.json"), {})
    lines = [
        "# Research report",
        "",
        "Incomplete contract: " + ", ".join(contract(root, config)),
        "",
        "Negative results and failed attempts are retained; mechanisms remain unverified without evidence.",
    ]
    reviews = []
    for eid, row in db.items():
        lines += ["", "## " + eid, "Status: " + row["status"]]
        for a in row["attempts"]:
            result = a.get("result", {})
            review = result.get("research_review", {})
            reviews.append(review)
            lines += [
                f"Attempt {a['attempt']}: {a['status']}",
                json.dumps(
                    {
                        k: result[k]
                        for k in ("error", "codes", "validation")
                        if k in result
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {k: v for k, v in review.items() if k != "data"}, ensure_ascii=False
                ),
            ]
    # Compare only common observed budgets, never unequal final iterations.
    usable = [r for r in reviews if r.get("data", {}).get("curve")]
    if len(usable) > 1:
        common = set.intersection(
            *[{x["step"] for x in r["data"]["curve"]} for r in usable]
        )
        lines += ["", "Comparable observed steps: " + str(sorted(common))]
        for r in usable:
            lines.append(
                json.dumps(
                    {
                        "evidence": r["evidence"],
                        "aligned_curve": [
                            x for x in r["data"]["curve"] if x["step"] in common
                        ],
                    }
                )
            )
        shared = set.intersection(*[set(r["facts"]) for r in usable])
        lines += [
            "Shared anomalies: " + str(sorted(shared)),
            "Unequal final iterations do not establish method superiority.",
        ]
        prediction_hashes = [
            r.get("data", {}).get("diagnostics", {}).get("predictions_sha256")
            for r in usable
        ]
        if prediction_hashes[0] and len(set(prediction_hashes)) == 1:
            lines += [
                "All compared methods report the same prediction hash: " + prediction_hashes[0],
                "This is a shared-output observation; verify model selection and evaluation inputs before attributing method differences.",
            ]
        for anomaly in analysis_engine.shared_anomalies(usable):
            lines += ["", "### Cross-experiment anomaly", json.dumps(anomaly, ensure_ascii=False)]
    if len(usable) > 1:
        checkpoint_hashes = [_best_checkpoint_hash(r) for r in usable]
        if checkpoint_hashes[0] and len(set(checkpoint_hashes)) == 1:
            lines += [
                "All best checkpoint hashes are identical: " + checkpoint_hashes[0],
                "Compare post-initialization peaks separately; identical best weights do not demonstrate training gains.",
            ]
        registry_rows = list(db.values())
        contrasts = analysis_engine.ablation_contrasts(registry_rows)
        lines += ["", "## Ablation control checks", json.dumps(contrasts, ensure_ascii=False)]
        if all(
            row.get("initialization_hash")
            and row.get("attempts")
            and _best_checkpoint_hash(
                row["attempts"][-1].get("result", {}).get("research_review", {})
            ) == row.get("initialization_hash")
            for row in registry_rows if row.get("status") == "succeeded"
        ) and any(row.get("status") == "succeeded" for row in registry_rows):
            lines += ["All successful experiments selected their initialization checkpoint as best; subsequent training produced no selected-model gain. Post-initialization peaks are reported separately above."]
    lines += [
        "",
        "## Hypothesis decisions",
        json.dumps(read(paths.internal_path(root, "hypotheses.json"), {}), ensure_ascii=False),
    ]
    paths.internal_path(root, "research_report.md").write_text("\n".join(lines) + "\n")


def apply_updates(root, updates):
    """Model supplies structured memory changes, scheduler owns state writes."""
    root = Path(root)
    issues = []
    normalized = protocol.validate_updates(updates, issues, require_all=False)
    if issues:
        raise protocol.OutputValidationError(issues)
    changes = {name: value for name, value in normalized.items() if value is not None}
    if not changes:
        return
    initialize_memory(root)
    with lock(root):
        _commit_memory(root, changes)


def release_caches(root, owner):
    with lock(root):
        p = paths.internal_path(root, "cache_dependencies.json")
        db = read(p, {})
        for row in db.values():
            row["owners"] = [x for x in row["owners"] if x != owner]
        write(p, db)


def verify_snapshot(path):
    manifest = read(path / "manifest.json")
    if not manifest:
        raise ValueError("invalid snapshot manifest")
    legacy_revision = digest(manifest["files"])
    reference_revision = digest(
        {
            "files": manifest["files"],
            "historical_references": manifest.get("historical_references", []),
        }
    )
    if manifest["revision"] not in (legacy_revision, reference_revision):
        raise ValueError("invalid snapshot manifest")
    for name, (sha, executable) in manifest["files"].items():
        p = path / name
        if (
            p.is_symlink()
            or not p.resolve().is_relative_to(path.resolve())
            or filehash(p) != sha
        ):
            raise ValueError("snapshot integrity failure: " + name)


def abort_dispatch(root, reason):
    transaction = read(paths.internal_path(root, "dispatch.json"))
    if not transaction:
        return
    registry = Registry(root)
    db = read(paths.internal_path(root, "experiment_registry.json"), {})
    for eid, row in db.items():
        for a in row["attempts"]:
            if a["status"] == "running" and Path(a["owner"]).parent == Path(
                transaction["base"]
            ):
                registry.finish(
                    eid, a["attempt"], {"error": "dispatch_failed", "detail": reason}
                )
                release_caches(root, a["owner"])
                Snapshots(paths.snapshot_store(read(paths.internal_path(root, "config.json"), {}), root)).release(
                    row["code_revision"], str(Path(a["owner"]) / "src")
                )
    write(paths.internal_path(root, "dispatch_failure.json"), dict(transaction=transaction, reason=reason))
    (paths.internal_path(root, "dispatch.json")).unlink()


def export_reports(root):
    destination = root / "reports"
    destination.mkdir(parents=True, exist_ok=True)
    manifest = {}
    approval = update_value(root, "public_artifacts.json", {}) or {}
    for name in (
        "research_report.md",
        "analysis_report.md",
        "ablation_report.md",
        "hypothesis_report.md",
        "failure_report.md",
    ):
        p = paths.internal_path(root, name)
        generated = name == "research_report.md"
        approved = approval.get(name) == {
            "aggregate_only": True,
            "contains_sensitive_data": False,
        }
        if (
            (generated or approved)
        ):
            content = update_value(root, name) if not generated else None
            if content is None and p.is_file() and not p.is_symlink():
                content = p.read_text(errors="replace")
            if not isinstance(content, str) or len(content.encode()) >= 10 * 1024**2:
                continue
            if SENSITIVE_EXPORT.search(content) or re.search(
                r"/(?:home|mnt|scratch|tmp|data)/[^\s\"']+", content
            ):
                continue
            (destination / name).write_text(content)
            manifest[name] = filehash(destination / name)
    current_manifest = read(destination / "export_manifest.json", {}) or {}
    current_manifest.update(manifest)
    write(destination / "export_manifest.json", current_manifest)


def export_comparison(root):
    """Publish only registry labels and aggregate numeric validation metrics."""
    destination = Path(root) / "reports"
    destination.mkdir(parents=True, exist_ok=True)
    db = read(paths.internal_path(Path(root), "experiment_registry.json"), {}) or {}
    metrics = sorted({key for row in db.values() for key, value in row.get("metrics", {}).items() if type(value) in (int, float) and math.isfinite(value)})
    lines = ["# Experiment comparison", "", "Aggregate validation metrics exported by the Agent.", ""]
    if metrics:
        lines.append("| Experiment | Method | Variant | Seed | Status | " + " | ".join(metrics) + " |")
        lines.append("|---|---|---|---:|---|" + "|".join("---:" for _ in metrics) + "|")
        for row in sorted(db.values(), key=lambda item: item.get("display_name", item["experiment_id"])):
            values = [row.get("metrics", {}).get(key, "") for key in metrics]
            lines.append(
                "| " + " | ".join(str(value).replace("|", "\\|") for value in (
                    row.get("display_name", row["experiment_id"]), row.get("method", ""),
                    row.get("identity", {}).get("variant", ""), row.get("seed", ""),
                    row.get("status", ""), *values,
                )) + " |"
            )
    else:
        lines.append("No aggregate validation metrics have been recorded.")
    path = destination / "experiment-comparison.md"
    path.write_text("\n".join(lines) + "\n")
    manifest_path = destination / "export_manifest.json"
    manifest = read(manifest_path, {}) or {}
    manifest[path.name] = filehash(path)
    write(manifest_path, manifest)
