"""Read-only storage inventory and conservative snapshot garbage collection."""

from pathlib import Path
import json
import os

import research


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
    store = Path(store)
    boundary = store.resolve()
    return sorted(
        p.parent for p in store.glob("*/*/state.json")
        if not p.parent.is_symlink() and p.parent.resolve().is_relative_to(boundary)
    )


def snapshot_rows(root):
    directory = root / "code_versions"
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
    directory = root / "code_versions"
    base = directory.resolve()
    if directory.is_symlink() or not base.is_relative_to(root.resolve()):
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
    projects = []
    totals = {key: 0 for key in ("snapshots", "runs", "checkpoints", "artifacts", "caches", "agent_state")}
    for root in roots:
        snapshots = tree_bytes(root / "code_versions")
        runs = tree_bytes(root / "runs")
        artifacts = tree_bytes(root / "artifacts")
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
        config = research.read(root / "config.json", {})
        projects.append({
            "root": str(root),
            "project": config.get("project"),
            "project_slug": config.get("project_slug"),
            "task_slug": config.get("task_slug"),
            "snapshots": snapshot_rows(root),
            "usage": values,
            "gc_candidates": gc_plan(root),
        })
    return {"projects": projects, "totals": totals, "reclaimable_bytes": sum(x["bytes"] for p in projects for x in p["gc_candidates"])}


def collect(store, dry_run=True):
    plans = []
    for root in run_roots(store):
        local = gc_plan(root)
        for item in local:
            plans.append(item | {"root": str(root)})
        if not dry_run and local:
            research.Snapshots(root / "code_versions").collect()
    return {"dry_run": dry_run, "operations": plans, "bytes": sum(x["bytes"] for x in plans)}


def render(value):
    return json.dumps(value, ensure_ascii=False, indent=2)
