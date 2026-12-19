"""Read-only storage inventory and conservative snapshot garbage collection."""

from pathlib import Path
import json
import os

import research
import paths


WEIGHT_SUFFIXES = {".pt", ".pth", ".ckpt", ".safetensors"}


def tree_bytes(path):
    path = Path(path)
    if not path.exists() or path.is_symlink():
        return 0
    total = 0
    for base, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
        for name in files:
            item = Path(base) / name
            if not item.is_symlink():
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
    return total


def run_roots(store):
    return paths.iter_run_roots(Path(store), include_legacy=True)


def snapshot_rows(root):
    config = research.read(paths.internal_path(root, "config.json"), {}) or {}
    directory = paths.snapshot_store(config, root)
    db = research.read(directory / "index.json", {})
    return [
        {
            "revision": revision,
            "owners": list(value.get("owners", [])),
            "bytes": value.get("bytes", tree_bytes(directory / revision)),
            "rebuildable": bool(value.get("rebuildable")),
            "archive": value.get("archive"),
        }
        for revision, value in sorted(db.items())
    ]


def cache_bytes(root):
    root = Path(root)
    total = tree_bytes(root / "caches") + tree_bytes(root / "cache")
    dependencies = research.read(root / "cache_dependencies.json", {})
    seen = set()
    for row in dependencies.values():
        try:
            path = Path(row["dependency"]["path"])
            resolved = path.resolve(strict=True)
        except (KeyError, OSError, TypeError):
            continue
        if resolved in seen or path.is_symlink():
            continue
        seen.add(resolved)
        total += tree_bytes(resolved)
    return total


def gc_plan(root):
    root = Path(root)
    config = research.read(paths.internal_path(root, "config.json"), {}) or {}
    directory = paths.snapshot_store(config, root)
    base = directory.resolve()
    if directory.is_symlink():
        return []
    db = research.read(directory / "index.json", {})
    result = []
    for revision, value in sorted(db.items()):
        target = directory / revision
        archive = Path(value.get("archive", "/nonexistent"))
        safe = (
            bool(__import__("re").fullmatch("[a-f0-9]{64}", revision))
            and target.parent.resolve() == base
            and not target.is_symlink()
            and value.get("rebuildable") is True
            and not value.get("owners")
            and archive.is_file()
            and research.filehash(archive) == value.get("archive_hash")
        )
        if safe:
            result.append({"path": str(target), "bytes": tree_bytes(target), "reason": "verified_rebuildable_unreferenced_snapshot"})
    return result


def inventory(store):
    roots = run_roots(store)
    project_rows = {}
    totals = {key: 0 for key in ("snapshots", "runs", "checkpoints", "artifacts", "caches", "agent_state")}
    seen_snapshot_stores = set()
    for root in roots:
        config = research.read(paths.internal_path(root, "config.json"), {}) or {}
        snapshot_store = paths.snapshot_store(config, root)
        snapshot_key = str(snapshot_store.resolve())
        snapshots = 0 if snapshot_key in seen_snapshot_stores else tree_bytes(snapshot_store)
        seen_snapshot_stores.add(snapshot_key)
        runs = tree_bytes(root / "runs")
        runs += tree_bytes(root / "experiments")
        artifacts = tree_bytes(root / "artifacts")
        artifacts += tree_bytes(root / "reports")
        caches = cache_bytes(root)
        checkpoints = 0
        for base in (root / "runs", root / "checkpoints"):
            if base.exists():
                checkpoints += sum(
                    p.stat().st_size
                    for p in base.rglob("*")
                    if p.is_file() and not p.is_symlink() and p.suffix.lower() in WEIGHT_SUFFIXES
                )
        total = tree_bytes(root)
        agent_state = max(0, total - snapshots - runs - artifacts - caches)
        values = dict(snapshots=snapshots, runs=runs, checkpoints=checkpoints, artifacts=artifacts, caches=caches, agent_state=agent_state)
        for key, value in values.items():
            totals[key] += value
        project_root = root.parent.parent.parent if root.parent.parent.name == "tasks" else root.parent
        row = project_rows.setdefault(str(project_root), {
            "root": str(project_root),
            "project": config.get("project"),
            "project_slug": config.get("project_slug"),
            "project_id": research.read(project_root / "project.json", {}).get("project_id"),
            "snapshots": snapshot_rows(root) if snapshot_key in seen_snapshot_stores and snapshots else [],
            "tasks": [],
            "usage": {key: 0 for key in values},
            "gc_candidates": [],
        })
        row["tasks"].append({"task": config.get("task_slug"), "run": str(root), "usage": values})
        for key, value in values.items():
            row["usage"][key] += value
        candidates = gc_plan(root)
        known = {item["path"] for item in row["gc_candidates"]}
        row["gc_candidates"].extend(item for item in candidates if item["path"] not in known)
    projects = list(project_rows.values())
    for project in projects:
        project["snapshots"] = snapshot_rows(Path(project["tasks"][0]["run"])) if project["tasks"] else []
    return {"projects": projects, "totals": totals, "reclaimable_bytes": sum(x["bytes"] for p in projects for x in p["gc_candidates"])}


def collect(store, dry_run=True):
    plans = []
    collected = set()
    for root in run_roots(store):
        config = research.read(paths.internal_path(root, "config.json"), {}) or {}
        snapshot_store = paths.snapshot_store(config, root)
        if str(snapshot_store.resolve()) in collected:
            continue
        collected.add(str(snapshot_store.resolve()))
        local = gc_plan(root)
        for item in local:
            plans.append(item | {"root": str(root)})
        if not dry_run and local:
            research.Snapshots(snapshot_store).collect()
    return {"dry_run": dry_run, "operations": plans, "bytes": sum(x["bytes"] for x in plans)}


def render(value):
    return json.dumps(value, ensure_ascii=False, indent=2)
