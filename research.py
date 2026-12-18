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

import analysis_engine

MEMORY = (
    "hypotheses.json",
    "experiment_registry.json",
    "findings.md",
    "failed_approaches.md",
    "unresolved_questions.md",
    "next_decisions.md",
)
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
    return json.loads(p.read_text()) if p.exists() else default


def write(p, value):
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
    with (root / ".research.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def slug(value):
    value = re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
    if not value:
        raise ValueError("empty project/task slug")
    return value[:63]


def filehash(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def memory(root):
    for name in MEMORY:
        p = root / name
        if not p.exists():
            if name.endswith(".json"):
                write(p, {})
            else:
                p.write_text("# " + name[:-3] + "\n")
    return {name: (root / name).read_text() for name in MEMORY}


class Snapshots:
    """Content-addressed source manifests; never mutate user's Git index or checkout.

    Copies only allowlisted small code files once per revision. Dirty/untracked
    source bytes are part of the revision. Symlinks fail closed.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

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
        revision = digest(entries)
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
                        tmp / "manifest.json", {"revision": revision, "files": entries}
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

    def attempt(self, spec, revision, owner):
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
            p = self.root / "experiment_registry.json"
            db = read(p, {})
            config = read(self.root / "config.json", {})
            project_slug = config.get("project_slug", "project")
            task_slug = config.get("task_slug", "research")
            project_id = digest(str(Path(config.get("project", ".")).resolve()))[:16]
            identity = dict(spec, code_revision=revision)
            if eid in db and db[eid]["identity"] != identity:
                raise ValueError("experiment identity collision; use a new variant")
            row = db.setdefault(
                eid,
                dict(
                    experiment_id=eid,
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
                        self.root / "artifacts" / project_slug / task_slug / eid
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
            n = len(row["attempts"]) + 1
            row["attempts"].append({"attempt": n, "owner": owner, "status": "running"})
            row["attempts"][-1]["started_at"] = time.time()
            row["status"] = "running"
            write(p, db)
        return eid, n

    def finish(self, eid, attempt, result):
        with lock(self.root):
            p = self.root / "experiment_registry.json"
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


def cache_acquire(root, dependency, owner, spec):
    """Never delete shared cache/weights. Bind content and all semantic inputs."""
    for k in (
        "checkpoint_hash",
        "dataset_split_hash",
        "method_config_hash",
        "sha256",
        "path",
    ):
        if not dependency.get(k):
            raise ValueError("cache missing " + k)
    if (
        dependency["checkpoint_hash"] != spec["initialization_hash"]
        or dependency["dataset_split_hash"] != spec["dataset_split_hash"]
        or dependency["method_config_hash"] != digest(spec.get("params", {}))
    ):
        raise ValueError("incompatible cache binding")
    if filehash(Path(dependency["path"])) != dependency["sha256"]:
        raise ValueError("cache corrupt")
    with lock(root):
        p = root / "cache_dependencies.json"
        db = read(p, {})
        row = db.setdefault(
            digest(dependency), {"dependency": dependency, "owners": []}
        )
        if owner not in row["owners"]:
            row["owners"].append(owner)
        write(p, db)


def analyze(output, spec, metric, direction):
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
    if budget.get("optimizer_steps", 0) < spec.get("params", {}).get(
        "training_budget", 0
    ):
        questions.append("effective optimizer steps below planned budget")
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
        if src.suffix.lower() in (".json", ".csv", ".md", ".svg"):
            text = src.read_text(errors="replace")
            if SENSITIVE_EXPORT.search(text):
                raise ValueError("possible undeclared subject identifier: " + name)
            if re.search(r"/(?:home|mnt|scratch|tmp|data)/[^\s\"']+", text):
                raise ValueError("sensitive or machine-local path in export: " + name)
        # Review contains raw sample diagnostics; export only an aggregate projection.
        if name == "analysis_review.json":
            value = read(src)
            value.pop("data", None)
            write(destination / name, value)
        elif name == "validation.json":
            metrics = read(src)
            if (
                not isinstance(metrics, dict)
                or not metrics
                or not all(
                    isinstance(v, (int, float)) and math.isfinite(v)
                    for v in metrics.values()
                )
            ):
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
    db = read(root / "experiment_registry.json", {})
    evidence = read(root / "completion_evidence.json", {})
    missing = []
    matrix = config.get("experiment_matrix", [])
    if not matrix or any(
        e not in db or db[e]["status"] not in ("succeeded", "failed") for e in matrix
    ):
        missing.append("matrix")
    hypotheses = read(root / "hypotheses.json", {})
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
    for check, name in report_files.items():
        content = (root / name).read_text() if (root / name).is_file() else ""
        normalized = content.strip().lower()
        words = re.findall(r"[\w-]+", normalized)
        if len(content.strip()) < 100 or len(set(words)) < 8 or normalized in ("todo", "tbd", "n/a"):
            missing.append(check)
        if not (root / "artifacts" / "reports" / name).is_file():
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
                dest = Path(row["result_directory"]) / f"attempt-{attempt['attempt']}"
                if not (dest / "export_manifest.json").is_file():
                    missing.append("export:" + row["experiment_id"])
        if row["status"] == "running":
            missing.append(row["experiment_id"] + ":running")
        if row["status"] == "succeeded":
            review = row["attempts"][-1]["result"].get("research_review", {})
            if review.get("missing", ["analysis"]) or review.get("unresolved"):
                missing.append(row["experiment_id"] + ":analysis")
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
        p = root / "supplemental_plans.json"
        plans = read(p, [])
        if owner and any(x.get("owner") == owner for x in plans):
            return
        if owner:
            plan = dict(plan, owner=owner)
        if len(plans) >= 6 or len({x["round"] for x in plans} | {plan["round"]}) > 3:
            raise ValueError("diagnostic budget exhausted")
        plans.append(plan)
        write(p, plans)


def report(root, config):
    db = read(root / "experiment_registry.json", {})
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
        checkpoint_hashes = [
            r["data"].get("checkpoints", {}).get("best", {}).get("sha256")
            for r in usable
        ]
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
            and row["attempts"][-1].get("result", {}).get("research_review", {}).get("data", {}).get("checkpoints", {}).get("best", {}).get("sha256") == row.get("initialization_hash")
            for row in registry_rows if row.get("status") == "succeeded"
        ) and any(row.get("status") == "succeeded" for row in registry_rows):
            lines += ["All successful experiments selected their initialization checkpoint as best; subsequent training produced no selected-model gain. Post-initialization peaks are reported separately above."]
    lines += [
        "",
        "## Hypothesis decisions",
        json.dumps(read(root / "hypotheses.json", {}), ensure_ascii=False),
    ]
    (root / "research_report.md").write_text("\n".join(lines) + "\n")


def apply_updates(root, updates):
    """Model supplies structured memory changes, scheduler owns state writes."""
    if not isinstance(updates, dict):
        raise ValueError("research_updates must be an object")
    allowed = set(MEMORY) - {"experiment_registry.json"} | {
        "completion_evidence.json",
        "analysis_report.md",
        "ablation_report.md",
        "hypothesis_report.md",
        "failure_report.md",
        "public_artifacts.json",
    }
    for name, value in updates.items():
        if name not in allowed:
            raise ValueError("unknown research update")
        if value is None:
            continue
        if name.endswith(".json"):
            if isinstance(value, str):
                value = json.loads(value)
            if not isinstance(value, dict):
                raise ValueError("structured research update required")
            write(root / name, value)
        else:
            if not isinstance(value, str):
                raise ValueError("text memory update required")
            # Append history; rollover never erases earlier findings.
            with (root / name).open("a") as f:
                f.write("\n" + value + "\n")


def release_caches(root, owner):
    with lock(root):
        p = root / "cache_dependencies.json"
        db = read(p, {})
        for row in db.values():
            row["owners"] = [x for x in row["owners"] if x != owner]
        write(p, db)


def verify_snapshot(path):
    manifest = read(path / "manifest.json")
    if not manifest or digest(manifest["files"]) != manifest["revision"]:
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
    transaction = read(root / "dispatch.json")
    if not transaction:
        return
    registry = Registry(root)
    db = read(root / "experiment_registry.json", {})
    for eid, row in db.items():
        for a in row["attempts"]:
            if a["status"] == "running" and Path(a["owner"]).parent == Path(
                transaction["base"]
            ):
                registry.finish(
                    eid, a["attempt"], {"error": "dispatch_failed", "detail": reason}
                )
                release_caches(root, a["owner"])
                Snapshots(root / "code_versions").release(
                    row["code_revision"], str(Path(a["owner"]) / "src")
                )
    write(root / "dispatch_failure.json", dict(transaction=transaction, reason=reason))
    (root / "dispatch.json").unlink()


def export_reports(root):
    destination = root / "artifacts" / "reports"
    destination.mkdir(parents=True, exist_ok=True)
    manifest = {}
    approval = read(root / "public_artifacts.json", {})
    for name in (
        "research_report.md",
        "analysis_report.md",
        "ablation_report.md",
        "hypothesis_report.md",
        "failure_report.md",
    ):
        p = root / name
        generated = name == "research_report.md"
        approved = approval.get(name) == {
            "aggregate_only": True,
            "contains_sensitive_data": False,
        }
        if (
            (generated or approved)
            and p.is_file()
            and not p.is_symlink()
            and p.stat().st_size < 10 * 1024**2
        ):
            content = p.read_text(errors="replace")
            if SENSITIVE_EXPORT.search(content) or re.search(
                r"/(?:home|mnt|scratch|tmp|data)/[^\s\"']+", content
            ):
                raise ValueError("unsafe research report export: " + name)
            shutil.copyfile(p, destination / name)
            manifest[name] = filehash(destination / name)
    write(destination / "export_manifest.json", manifest)
