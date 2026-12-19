"""Conservative, resumable legacy run migration. Dry-run is strictly read-only."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid

import lab
import paths
import research


PATH_FIELDS = {
    "folders", "base", "dir", "owner", "result_directory", "output_directory",
    "artifact_directory", "call_directory", "validation_path", "raw_ref", "cwd",
}


def _tree_bytes(root):
    total = 0
    for path in Path(root).rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def _run_bytes(root, snapshot_store):
    root = Path(root)
    snapshot_store = Path(snapshot_store).resolve()
    total = 0
    for base, dirs, files in os.walk(root, followlinks=False):
        current = Path(base).resolve()
        dirs[:] = [
            name for name in dirs
            if not (current / name).is_symlink()
            and not (current / name).resolve().is_relative_to(snapshot_store)
        ]
        for name in files:
            path = Path(base) / name
            if path.is_symlink() or path.resolve().is_relative_to(snapshot_store):
                continue
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return total


def _first_existing(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _config(root):
    return lab.read(paths.internal_path(root, "config.json"))


def _snapshot_revisions(root):
    revisions = set()
    for path in Path(root).rglob("job.json"):
        try:
            job = lab.read(path) or {}
        except (OSError, ValueError):
            continue
        revision = job.get("code_revision")
        if isinstance(revision, str) and len(revision) == 64:
            revisions.add(revision)
    registry = research.read(paths.internal_path(root, "experiment_registry.json"), {}) or {}
    revisions.update(row.get("code_revision") for row in registry.values() if isinstance(row.get("code_revision"), str) and len(row["code_revision"]) == 64)
    return revisions


def plan(source, project_map=None):
    source = Path(source).expanduser().resolve(strict=True)
    if not source.is_dir():
        raise ValueError("migration source must be a task run directory")
    if paths.is_new_run(source):
        raise ValueError("run already uses the external task layout; no migration is needed")
    config = _config(source)
    configured_project = Path(config["project"]).expanduser()
    mapping = None
    if project_map:
        old, new = project_map
        old_path = Path(old).expanduser().resolve(strict=False)
        configured_abs = configured_project.resolve(strict=False)
        if old_path != configured_abs:
            raise ValueError(
                f"explicit project mapping source does not match config.project: {old_path} != {configured_abs}"
            )
        project_source = Path(new).expanduser().resolve(strict=True)
        mapping = {"from": str(old_path), "to": str(project_source)}
    else:
        project_source = configured_project.resolve(strict=True)
    state = research.read(paths.internal_path(source, "state.json"), {}) or {}
    project_display = project_source.name
    project_target = paths.preview_project(project_source, project_display)
    task_slug = paths.slug(config.get("task_slug", "research"))
    run_id = "migrated-" + paths.slug(source.name)[:35] + "-" + hashlib.sha256(os.fsencode(str(source))).hexdigest()[:8]
    target = paths.task_run_path(project_target, task_slug, run_id)
    staging = target.with_name("." + target.name + ".migration-staging")
    legacy_pointer = source.parent / "current.json"
    legacy_current = None
    if legacy_pointer.is_file():
        try:
            legacy_current = json.loads(legacy_pointer.read_text())
        except ValueError:
            legacy_current = None
    points_to_source = legacy_current == source.name or (
        isinstance(legacy_current, dict) and legacy_current.get("run") in (source.name, str(source))
    )
    new_pointer = project_target / "current.json"
    revisions = sorted(_snapshot_revisions(source))
    snapshot_store = paths.snapshot_store(config, source)
    conflicts = []
    checks = []
    for name in paths.INTERNAL_FILES:
        root_file = source / name
        hidden_file = source / ".internal" / name
        if root_file.is_file() and hidden_file.is_file():
            try:
                identical = research.filehash(root_file) == research.filehash(hidden_file)
            except OSError:
                identical = False
            if not identical:
                conflicts.append(f"ambiguous duplicate internal file: {root_file} and {hidden_file}")
    if lab.running(source):
        conflicts.append("scheduler lock is active")
    supervisor_lock = paths.internal_path(source, "supervisor.lock")
    if supervisor_lock.exists():
        with supervisor_lock.open("a") as stream:
            try:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                conflicts.append("supervisor lock is active")
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
    for folder_name in state.get("folders", []):
        lock = Path(folder_name) / "lock"
        if lock.is_file():
            with lock.open("rb") as stream:
                try:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(stream, fcntl.LOCK_UN)
                except BlockingIOError:
                    conflicts.append(f"active worker lock: {lock}")
    published_progress = target / ".internal" / "migration-progress.json"
    published_info = research.read(published_progress, {}) if published_progress.is_file() else {}
    published_matches = bool(
        isinstance(published_info, dict)
        and published_info.get("source") == str(source)
        and published_info.get("stage") in ("verified", "indexed")
    )
    if target.exists() and not published_matches:
        conflicts.append(f"target already exists and is not this migration: {target}")
    stage_marker_path = staging / "migration-owner.json"
    stage_marker = research.read(stage_marker_path, {}) if stage_marker_path.is_file() else {}
    staging_matches = bool(
        isinstance(stage_marker, dict)
        and stage_marker.get("source") == str(source)
        and stage_marker.get("target") == str(target)
    )
    if staging.exists() and not staging_matches:
        conflicts.append(f"staging path exists without matching migration identity: {staging}")
    if (source / "migration-owner.json").exists():
        conflicts.append(f"reserved migration marker already exists in source: {source / 'migration-owner.json'}")
    if project_target.exists():
        metadata_path = project_target / "project.json"
        expected_id, _ = paths.project_identity(project_source)
        if not metadata_path.is_file() or (research.read(metadata_path, {}) or {}).get("project_id") != expected_id:
            conflicts.append(f"project identity metadata conflict: {project_target}")
    missing_snapshots = [revision for revision in revisions if not (snapshot_store / revision).is_dir()]
    if missing_snapshots:
        conflicts.append("missing referenced code snapshots: " + ", ".join(missing_snapshots))
    dispatch = research.read(paths.internal_path(source, "dispatch.json"))
    if dispatch:
        dispatch_base = Path(dispatch.get("base", ""))
        checks.append({"dispatch": str(dispatch_base), "exists": dispatch_base.is_dir()})
        if not dispatch_base.is_dir():
            conflicts.append(f"dispatch journal points to missing path: {dispatch_base}")
    registry = research.read(paths.internal_path(source, "experiment_registry.json"), {}) or {}
    checks.append({"registry_entries": len(registry), "active_attempts": sum(1 for row in registry.values() for attempt in row.get("attempts", []) if attempt.get("status") == "running")})
    index = research.read(snapshot_store / "index.json", {}) or {}
    checks.append({"snapshot_owner_refs": {revision: len(index.get(revision, {}).get("owners", [])) for revision in revisions}})
    source_links = []
    for link in source.rglob("src"):
        if not link.is_symlink():
            continue
        resolved = link.resolve(strict=False)
        revision = resolved.name
        source_links.append({"path": str(link.relative_to(source)), "target": os.readlink(link), "revision": revision})
        if revision not in revisions or not (snapshot_store / revision).is_dir():
            conflicts.append(f"src link does not identify a referenced immutable snapshot: {link} -> {os.readlink(link)}")
    checks.append({"src_links": source_links})
    snapshot_bytes = sum(
        _tree_bytes(snapshot_store / revision)
        for revision in revisions if (snapshot_store / revision).is_dir()
    )
    run_bytes = _run_bytes(source, snapshot_store)
    destination_parent = _first_existing(paths.DATA_ROOT)
    destination_device = destination_parent.stat().st_dev
    source_device = source.stat().st_dev
    available_bytes = shutil.disk_usage(destination_parent).free
    if available_bytes < run_bytes + snapshot_bytes:
        conflicts.append(f"insufficient destination space: need {run_bytes + snapshot_bytes}, available {available_bytes}")
    return {
        "source": str(source), "target": str(target), "staging": str(staging),
        "project_source": str(project_source), "project_target": str(project_target),
        "project_mapping": mapping,
        "project_display": project_display,
        "legacy_current_pointer": str(legacy_pointer) if legacy_pointer.exists() else None,
        "legacy_pointer_points_to_source": points_to_source,
        "new_pointer_exists": new_pointer.exists(),
        "task_slug": task_slug, "run_id": run_id,
        "snapshot_source": str(snapshot_store),
        "snapshot_target": str(project_target / "code-versions"),
        "snapshot_revisions": revisions,
        "source_fingerprint": _source_fingerprint(source),
        "published_pending_pointer": published_matches,
        "resumable_staging": staging_matches,
        "run_bytes": run_bytes, "snapshot_bytes": snapshot_bytes,
        "estimated_bytes": run_bytes + snapshot_bytes,
        "available_bytes": available_bytes,
        "cross_device": source_device != destination_device,
        "conflicts": conflicts,
        "reference_checks": checks,
        "operations": [
            "verify scheduler and every worker lock are inactive",
            "copy task directory to a destination staging directory",
            "copy and verify referenced immutable snapshots",
            "move known internal files under .internal and rewrite approved path fields",
            "verify copied files and snapshot manifests",
            "atomically publish the new task directory; update current pointer only when it still refers to this source and no newer pointer exists",
            "retain the complete source tree unchanged",
        ],
    }


def _copy_snapshot(source_store, target_store, revision):
    source = Path(source_store) / revision
    target = Path(target_store) / revision
    if not source.is_dir():
        raise ValueError(f"required code snapshot missing: {source}")
    research.verify_snapshot(source)
    target_store = Path(target_store)
    target_store.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.exists():
        research.verify_snapshot(target)
        if research.filehash(target / "manifest.json") != research.filehash(source / "manifest.json"):
            raise ValueError(f"snapshot revision collision: {revision}")
        return target
    staging = target_store / ("." + revision + ".migration-" + uuid.uuid4().hex[:8])
    shutil.copytree(source, staging, symlinks=True)
    research.verify_snapshot(staging)
    staging.rename(target)
    return target


def _remap_value(value, old_root, new_root, key=None):
    if isinstance(value, dict):
        return {name: _remap_value(child, old_root, new_root, name) for name, child in value.items()}
    if isinstance(value, list):
        return [_remap_value(child, old_root, new_root, key) for child in value]
    if isinstance(value, str) and (key in PATH_FIELDS or key == "folders"):
        old = str(old_root)
        if value == old or value.startswith(old + os.sep):
            return str(new_root) + value[len(old):]
    return value


def _file_manifest(root):
    result = {}
    transient_locks = {"scheduler.lock", "supervisor.lock", "migration.lock", "dispatch.lock"}
    for path in Path(root).rglob("*"):
        if path.is_file() and not path.is_symlink() and path.name not in transient_locks:
            rel = path.relative_to(root).as_posix()
            result[rel] = research.filehash(path)
    return result


def _verify_staging(source, staging, target, project_source, snapshot_store):
    source = Path(source)
    staging = Path(staging)
    target = Path(target)
    snapshot_store = Path(snapshot_store).resolve()
    remapped_internal = {
        "state.json", "dispatch.json", "dispatch_failure.json",
        "experiment_registry.json", "cache_dependencies.json",
    }
    missing = []
    for name, digest in _file_manifest(source).items():
        source_file = source / name
        if source_file.resolve(strict=False).is_relative_to(snapshot_store):
            continue  # Referenced immutable snapshots are verified separately.
        relative = Path(name)
        if name == "README.md":
            candidate = staging / "reports" / "migration-original-README.md"
        elif relative.parent == Path(".") and relative.name in paths.INTERNAL_FILES:
            candidate = staging / ".internal" / relative.name
        else:
            candidate = staging / relative
        if not candidate.is_file():
            missing.append(name)
            continue
        if name == "README.md" or relative.name == "task.md":
            if research.filehash(candidate) != digest:
                missing.append(name + " (content mismatch)")
            continue
        if relative.name == "config.json" and relative.parent in (Path("."), Path(".internal")):
            expected = lab.read(source_file)
            expected["project"] = str(Path(project_source).resolve())
            expected["snapshot_store"] = str(target.parents[2] / "code-versions")
            if lab.read(candidate) != expected:
                missing.append(name + " (mapped config mismatch)")
            continue
        if relative.name in remapped_internal and relative.suffix == ".json":
            if lab.read(candidate) != _remap_value(lab.read(source_file), source, target):
                missing.append(name + " (mapped internal path mismatch)")
            continue
        if relative.name == "job.json":
            if lab.read(candidate) != _remap_value(lab.read(source_file), source, target):
                missing.append(name + " (mapped job path mismatch)")
            continue
        if research.filehash(candidate) != digest:
            missing.append(name + " (content mismatch)")
    for link in source.rglob("*"):
        if not link.is_symlink():
            continue
        if link.name != "src" and link.resolve(strict=False).is_relative_to(snapshot_store):
            continue
        relative = link.relative_to(source)
        candidate = staging / relative
        if not candidate.is_symlink():
            missing.append(relative.as_posix() + " (symlink missing)")
            continue
        if link.name == "src":
            revision = link.resolve(strict=False).name
            expected = target.parents[2] / "code-versions" / revision
            if candidate.resolve(strict=False) != expected.resolve(strict=False):
                missing.append(relative.as_posix() + " (snapshot link mismatch)")
        elif os.readlink(candidate) != os.readlink(link):
            missing.append(relative.as_posix() + " (symlink target changed)")
    return missing


def _source_fingerprint(root):
    value = _file_manifest(root)
    links = {
        path.relative_to(root).as_posix(): os.readlink(path)
        for path in Path(root).rglob("*") if path.is_symlink()
    }
    payload = {"files": value, "symlinks": links}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _prepare_staging(source, staging, target, config, revisions, project_source):
    source = Path(source)
    staging = Path(staging)
    if not staging.exists():
        staging.mkdir(parents=True, mode=0o700)
        lab.write(staging / "migration-owner.json", {"source": str(source), "target": str(target)})
    marker = research.read(staging / "migration-owner.json", {})
    if not isinstance(marker, dict) or marker.get("source") != str(source) or marker.get("target") != str(target):
        raise ValueError("staging directory belongs to another migration")
    for source_path in Path(source).rglob("*"):
        if source_path.is_symlink():
            staged_link = staging / source_path.relative_to(source)
            if staged_link.is_symlink():
                staged_link.unlink()
    snapshot_store = paths.snapshot_store(config, source)
    snapshot_top = None
    if snapshot_store.is_relative_to(source):
        snapshot_top = snapshot_store.relative_to(source).parts[0]

    def ignore(directory, names):
        names_to_skip = set()
        if Path(directory).resolve() == source.resolve():
            names_to_skip.update(("code_versions", "code-versions"))
            if snapshot_top:
                names_to_skip.add(snapshot_top)
        return names_to_skip.intersection(names)

    shutil.copytree(source, staging, dirs_exist_ok=True, symlinks=True, ignore=ignore)
    internal = staging / ".internal"
    internal.mkdir(mode=0o700, exist_ok=True)
    for name in paths.INTERNAL_FILES:
        old = staging / name
        new = internal / name
        if old.is_file():
            if not new.exists():
                shutil.copy2(old, new)
            old.unlink()
    # Update known data and journal paths only; do not rewrite arbitrary text.
    for name in ("state.json", "dispatch.json", "dispatch_failure.json", "experiment_registry.json", "cache_dependencies.json"):
        file = paths.internal_path(staging, name)
        if not file.is_file():
            continue
        value = lab.read(file)
        lab.write(file, _remap_value(value, source, target))
    for file in staging.rglob("job.json"):
        value = lab.read(file)
        lab.write(file, _remap_value(value, source, target))
    staged_config = paths.internal_path(staging, "config.json")
    copied_config = lab.read(staged_config)
    copied_config["project"] = str(Path(project_source).resolve())
    copied_config["snapshot_store"] = str(Path(target).parents[2] / "code-versions")
    lab.write(staged_config, copied_config)
    # Move copied legacy task instructions to the public, readable task root.
    copied_task = paths.internal_path(staging, "task.md")
    if copied_task.exists():
        shutil.copy2(copied_task, staging / "task.md")
    # Repoint frozen src links after the snapshots have been copied.
    for link in staging.rglob("src"):
        if not link.is_symlink():
            continue
        resolved = link.resolve(strict=False)
        revision = resolved.name
        if revision not in revisions:
            continue
        replacement = Path(target).parents[2] / "code-versions" / revision
        if replacement.exists():
            link.unlink()
            link.symlink_to(replacement, target_is_directory=True)
    readme = staging / "README.md"
    if readme.is_file():
        archive = staging / "reports" / "migration-original-README.md"
        archive.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(readme, archive)
    registry = research.read(paths.internal_path(staging, "experiment_registry.json"), {}) or {}
    entries = [
        "# Migrated research run", "", "## Reading entry points", "",
        "- Migration source: retained at its original location.",
        "- [Run status](reports/status.md)",
        "- [Final research report](reports/research_report.md) (only available after exporter approval)",
        "- [Experiment comparison](reports/experiment-comparison.md)",
        "- [Published artifact manifest](reports/export_manifest.json)",
        "- [Reports and evidence](reports/)",
        "- [Local experiment outputs](experiments/)",
        "- [Internal recovery records](.internal/)",
    ]
    if paths.internal_path(staging, "failures.jsonl").is_file():
        entries.append("- [Errors and fault evidence](.internal/failures.jsonl)")
    if paths.internal_path(staging, "recovery.jsonl").is_file():
        entries.append("- [Recovery history](.internal/recovery.jsonl)")
    entries += ["", "## Experiments", ""]
    if registry:
        for eid, row in sorted(registry.items()):
            label = row.get("display_name", eid)
            entries.append(f"- **{label}** — {row.get('status', 'unknown')}; identity `{row.get('identity_hash', 'unknown')}`")
    else:
        entries.append("No registered experiments.")
    entries += ["", "## Conclusion status", "Final conclusions remain unverified until the original completion contract is checked.", ""]
    readme.write_text("\n".join(entries))
    progress = internal / "migration-progress.json"
    lab.write(progress, {"source": str(source), "target": str(target), "stage": "copied", "created_at": time.time()})


def _activity_conflicts(source):
    source = Path(source)
    conflicts = []
    if lab.running(source):
        conflicts.append("scheduler is running")
    state = research.read(paths.internal_path(source, "state.json"), {}) or {}
    supervisor_lock = paths.internal_path(source, "supervisor.lock")
    if supervisor_lock.exists():
        with supervisor_lock.open("a") as stream:
            try:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                conflicts.append("supervisor is running")
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
    for folder_name in state.get("folders", []):
        worker_lock = Path(folder_name) / "lock"
        if not worker_lock.is_file():
            continue
        with worker_lock.open("a") as stream:
            try:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                conflicts.append(f"worker is running: {worker_lock}")
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
    return conflicts


def execute(plan_value):
    if plan_value["conflicts"]:
        raise ValueError("migration blocked: " + "; ".join(plan_value["conflicts"]))
    source = Path(plan_value["source"])
    migration_lock_path = paths.internal_path(source, "migration.lock")
    migration_lock_path.parent.mkdir(parents=True, exist_ok=True)
    with migration_lock_path.open("a") as migration_lock:
        import fcntl
        try:
            fcntl.flock(migration_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("migration already active for this source task") from exc
        try:
            activity = _activity_conflicts(source)
            if activity:
                raise ValueError("migration blocked by active task processes: " + "; ".join(activity))
            if _source_fingerprint(source) != plan_value["source_fingerprint"]:
                raise ValueError("migration source changed after dry-run; generate and review a new plan")
            return _execute_locked(plan_value)
        finally:
            fcntl.flock(migration_lock, fcntl.LOCK_UN)


def _execute_locked(plan_value):
    source = Path(plan_value["source"])
    target = Path(plan_value["target"])
    staging = Path(plan_value["staging"])
    project_source = Path(plan_value["project_source"])
    project_target = paths.preview_project(project_source, plan_value.get("project_display", project_source.name))
    target = paths.task_run_path(project_target, plan_value["task_slug"], plan_value["run_id"])
    staging = target.with_name("." + target.name + ".migration-staging")
    if target.exists():
        progress = research.read(target / ".internal" / "migration-progress.json", {})
        if isinstance(progress, dict) and progress.get("source") == str(source) and progress.get("stage") in ("verified", "indexed"):
            snapshot_target = project_target / "code-versions"
            _merge_snapshot_index(plan_value, snapshot_target, target)
            if progress.get("stage") != "indexed":
                lab.write(target / ".internal" / "migration-progress.json", dict(progress, stage="indexed", indexed_at=time.time()))
            _switch_current_if_source_unchanged(plan_value, project_target, target)
            return target
        raise ValueError(f"target already exists: {target}")
    project_target = paths.resolve_project(project_source, plan_value.get("project_display", project_source.name))
    target = paths.task_run_path(project_target, plan_value["task_slug"], plan_value["run_id"])
    staging = target.with_name("." + target.name + ".migration-staging")
    config = _config(source)
    snapshot_target = project_target / "code-versions"
    for revision in plan_value["snapshot_revisions"]:
        _copy_snapshot(plan_value["snapshot_source"], snapshot_target, revision)
    _prepare_staging(source, staging, target, config, plan_value["snapshot_revisions"], plan_value["project_source"])
    # Check each content path and each approved rewrite individually.
    missing = _verify_staging(
        source, staging, target, plan_value["project_source"], plan_value["snapshot_source"]
    )
    if missing:
        raise ValueError(f"staging verification failed: content missing for {missing[:5]}")
    lab.write(staging / ".internal" / "migration-progress.json", {"source": str(source), "target": str(target), "stage": "verified", "verified_at": time.time()})
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging.rename(target)
    _merge_snapshot_index(plan_value, snapshot_target, target)
    lab.write(target / ".internal" / "migration-progress.json", {"source": str(source), "target": str(target), "stage": "indexed", "indexed_at": time.time()})
    _switch_current_if_source_unchanged(plan_value, project_target, target)
    return target


def _merge_snapshot_index(plan_value, snapshot_target, target_run):
    """Merge migrated owners without overwriting refs from other task runs."""
    source_index = research.read(Path(plan_value["snapshot_source"]) / "index.json", {}) or {}
    index_path = Path(snapshot_target) / "index.json"
    with research.lock(Path(snapshot_target)):
        target_index = research.read(index_path, {}) or {}
        for revision in plan_value["snapshot_revisions"]:
            source_row = source_index.get(revision)
            if not isinstance(source_row, dict):
                continue
            incoming = json.loads(json.dumps(source_row))
            owners = []
            for owner in incoming.get("owners", []):
                if isinstance(owner, str) and (owner == plan_value["source"] or owner.startswith(plan_value["source"] + os.sep)):
                    owner = str(target_run) + owner[len(plan_value["source"]):]
                if owner not in owners:
                    owners.append(owner)
            existing = target_index.get(revision, {})
            existing = existing if isinstance(existing, dict) else {}
            merged = dict(incoming)
            merged.update(existing)
            merged_owners = list(existing.get("owners", []))
            for owner in owners:
                if owner not in merged_owners:
                    merged_owners.append(owner)
            merged["owners"] = merged_owners
            target_index[revision] = merged
        lab.write(index_path, target_index)


def _switch_current_if_source_unchanged(plan_value, project_target, target):
    if not plan_value.get("legacy_pointer_points_to_source"):
        return False
    legacy_pointer = Path(plan_value["legacy_current_pointer"])
    try:
        old_value = json.loads(legacy_pointer.read_text())
    except (OSError, ValueError):
        return False
    source = plan_value["source"]
    still_points_to_source = old_value == Path(source).name or (
        isinstance(old_value, dict) and old_value.get("run") in (Path(source).name, source)
    )
    if not still_points_to_source:
        return False
    return paths.set_current(project_target, target, plan_value["task_slug"], only_if_absent=True)

