"""Synthetic CPU-only benchmark. Does not inspect or copy model/data projects."""

import json
from pathlib import Path
import shutil
import tempfile
import time
from research import Snapshots


def measure():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
        root = Path(folder)
        source = root / "project"
        source.mkdir()
        for i in range(100):
            (source / f"module{i}.py").write_text("# source\n" * 1000)
        before = root / "before"
        before.mkdir()
        started = time.monotonic()
        for i in range(6):
            shutil.copytree(
                source, before / str(i)
            )  # benchmark old implementation only
        old_seconds = time.monotonic() - started
        old_bytes = sum(p.stat().st_size for p in before.rglob("*") if p.is_file())
        store = Snapshots(root / "after")
        started = time.monotonic()
        for i in range(6):
            store.acquire(source, str(i), {"min_free_gib": 0})
        seconds = time.monotonic() - started
        new_bytes = sum(p.stat().st_size for p in store.root.rglob("*") if p.is_file())
        return {
            "fixture": "100 code files, 6 experiments, one code version",
            "before": {"snapshot_count": 6, "bytes": old_bytes, "seconds": old_seconds},
            "after": {"snapshot_count": 1, "bytes": new_bytes, "seconds": seconds},
            "note": "Includes manifest hashing overhead. Historical snapshot copy timings were not recorded.",
        }


if __name__ == "__main__":
    Path("snapshot_benchmark.json").write_text(json.dumps(measure(), indent=2) + "\n")
