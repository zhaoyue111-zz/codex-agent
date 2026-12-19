from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import analysis_engine
import research
import storage
import lab
import paths
from analyzers.segmentation import analyze as analyze_segmentation


class SnapshotResourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "train.py").write_text("print('v1')\n")
        (self.project / "untracked_module.py").write_text("VALUE = 1\n")
        (self.project / "template.conf").write_text("a=1\n")
        self.store = research.Snapshots(self.base / "snapshots")

    def test_shared_version_dirty_source_and_explicit_resource(self):
        config = {
            "max_code_file_bytes": 2048,
            "min_free_gib": 0,
            "snapshot_include": [{"path": "template.conf", "max_bytes": 100, "allow_large": True}],
        }
        old, rev1 = self.store.acquire(self.project, "job1", config)
        reused, rev1b = self.store.acquire(self.project, "job2", config)
        self.assertEqual(old, reused)
        self.assertEqual(rev1, rev1b)
        self.assertTrue((old / "untracked_module.py").exists())
        self.assertEqual((old / "template.conf").read_text(), "a=1\n")
        (self.project / "train.py").write_text("print('v2')\n")
        new, rev2 = self.store.acquire(self.project, "job3", config)
        self.assertNotEqual(rev1, rev2)
        self.assertEqual((old / "train.py").read_text(), "print('v1')\n")
        self.assertEqual((new / "train.py").read_text(), "print('v2')\n")
        self.assertEqual(len(research.read(self.base / "snapshots/index.json")), 2)

    def test_oversize_and_data_checkpoint_resources_rejected(self):
        config = {"max_code_file_bytes": 2048, "min_free_gib": 0}
        config["snapshot_include"] = [{"path": "template.conf", "max_bytes": 2}]
        with self.assertRaisesRegex(ValueError, "max_bytes"):
            self.store.acquire(self.project, "x", config)
        config["snapshot_include"] = ["data/manifest.txt"]
        (self.project / "data").mkdir()
        (self.project / "data/manifest.txt").write_text("x")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.store.acquire(self.project, "x", config)
        config["snapshot_include"] = ["weights.pth"]
        (self.project / "weights.pth").write_text("weight")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.store.acquire(self.project, "x", config)

    def test_symlink_escape_rejected(self):
        outside = self.base / "outside.conf"
        outside.write_text("secret")
        (self.project / "escape.conf").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.store.acquire(
                self.project,
                "x",
                {"max_code_file_bytes": 2048, "min_free_gib": 0, "snapshot_include": ["escape.conf"]},
            )


class StorageAndIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "store"
        self.root = self.store / "project-id" / "run-id"
        self.root.mkdir(parents=True)
        (self.root / "state.json").write_text("{}")

    def spec(self):
        return {
            "method": "K0",
            "variant": "A",
            "seed": 42,
            "hypothesis_id": "H1",
            "params": {"training_budget": 2},
            "dataset_split_hash": "split",
            "initialization_hash": "init",
            "cache_dependencies": [],
        }

    def test_hierarchical_registry_retry_and_identity_conflict(self):
        research.write(self.root / "config.json", {"project": "/data/CUE-SFDA", "project_slug": "cue-sfda", "task_slug": "cross-instance-reference"})
        registry = research.Registry(self.root)
        eid, attempt = registry.attempt(self.spec(), "rev1", "owner-1")
        registry.finish(eid, attempt, {"error": "simulated"})
        eid2, attempt2 = registry.attempt(self.spec(), "rev1", "owner-2")
        row = research.read(self.root / "experiment_registry.json")[eid]
        self.assertEqual((eid, eid2, attempt, attempt2), ("K0_A_seed42", "K0_A_seed42", 1, 2))
        self.assertEqual(row["project_slug"], "cue-sfda")
        self.assertEqual(row["task_slug"], "cross-instance-reference")
        self.assertEqual(Path(row["result_directory"]).parts[-3:], ("cue-sfda", "cross-instance-reference", eid))
        with self.assertRaisesRegex(ValueError, "collision"):
            registry.attempt(self.spec(), "changed-revision", "owner-3")

    def test_gc_only_reclaims_verified_unreferenced_snapshot(self):
        versions = self.root / "code_versions"
        versions.mkdir()
        revision = "a" * 64
        snap = versions / revision
        snap.mkdir()
        (snap / "x.py").write_text("x")
        archive = self.root / "archive.tar"
        archive.write_bytes(b"immutable")
        research.write(versions / "index.json", {
            revision: {"owners": [], "bytes": 1, "rebuildable": True, "archive": str(archive), "archive_hash": research.filehash(archive)},
            "b" * 64: {"owners": ["active-job"], "bytes": 4, "rebuildable": True, "archive": str(archive), "archive_hash": research.filehash(archive)},
        })
        planned = storage.gc_plan(self.root)
        self.assertEqual(len(planned), 1)
        result = storage.collect(self.store, dry_run=True)
        self.assertEqual(len(result["operations"]), 1)
        self.assertTrue(snap.exists())
        storage.collect(self.store, dry_run=False)
        self.assertFalse(snap.exists())
        self.assertTrue(archive.exists())

    def test_gc_rejects_symlink_escape(self):
        versions = self.root / "code_versions"
        versions.mkdir()
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        marker = outside / "keep.txt"
        marker.write_text("do not delete")
        revision = "c" * 64
        (versions / revision).symlink_to(outside, target_is_directory=True)
        archive = self.root / "archive.tar"
        archive.write_bytes(b"archive")
        research.write(versions / "index.json", {
            revision: {"owners": [], "bytes": 100, "rebuildable": True, "archive": str(archive), "archive_hash": research.filehash(archive)},
        })
        self.assertEqual(storage.gc_plan(self.root), [])
        storage.collect(self.store, dry_run=False)
        self.assertTrue(marker.exists())

    def test_gc_uses_configured_external_snapshot_store(self):
        versions = Path(self.tmp.name) / "external-code-versions"
        source = Path(self.tmp.name) / "source"
        source.mkdir()
        (source / "x.py").write_text("x")
        snapshot, revision = research.Snapshots(versions).acquire(
            source, "synthetic-owner", {"max_code_file_bytes": 2048, "min_free_gib": 0}
        )
        archive = Path(self.tmp.name) / "verified.tar"
        archive.write_bytes(b"archive")
        index = research.read(versions / "index.json")
        index[revision].update(owners=[], rebuildable=True, archive=str(archive), archive_hash=research.filehash(archive))
        research.write(versions / "index.json", index)
        research.write(paths.internal_path(self.root, "config.json"), {
            "project": "/data/CUE-SFDA", "snapshot_store": str(versions)
        })
        operations = storage.collect(self.store, dry_run=False)
        self.assertTrue(operations["operations"])
        self.assertFalse(snapshot.exists())


class ResearchAnalysisTests(unittest.TestCase):
    @staticmethod
    def experiment(eid, scores, steps):
        curve = [{"step": step, "score": value} for step, value in zip(steps, scores)]
        data = {
            "curve": curve,
            "actual_config": {"method": eid.split("_")[0], "seed": 42, "metric_definition": "score@validation-v1", "curve": curve},
            "actual_budget": {"optimizer_steps": steps[-1]},
            "checkpoints": {"best": {"sha256": "common-init"}},
        }
        summary = analysis_engine.summarize(data, {"params": {"training_budget": steps[-1]}}, "score", "max")
        return {"experiment_id": eid, "status": "succeeded", "method": eid.split("_")[0], "seed": 42, "params": {"training_budget": steps[-1]}, "dataset_split_hash": "split", "initialization_hash": "init", "code_revision": "rev", "attempts": [{"result": {"research_review": {"data": data, "summary": summary, "facts": ["post-initialization training brought no gain"], "evidence": f"{eid}/analysis.json"}}}]}

    def test_simulated_cue_k0_k1_k3_k5_common_initialization_and_decline(self):
        names = ["K0_A_seed42", "K1_AB_seed42", "K3_R5_ABC_seed42", "K5_R5_ABCD_seed42"]
        rows = [self.experiment(name, [0.80, 0.76, 0.72], [0, 1, 2]) for name in names]
        reviews = [row["attempts"][0]["result"]["research_review"] for row in rows]
        anomalies = analysis_engine.shared_anomalies(reviews)
        self.assertEqual(len(anomalies), 1)
        self.assertIn("all experiments peak at common initialization", anomalies[0]["fact"])
        compared = analysis_engine.compare_rows(rows[0], self.experiment("K1_AB_seed42", [0.80, 0.75, 0.70], [0, 2, 4]))
        self.assertFalse(compared["checks"]["actual_steps_same"])
        self.assertEqual(compared["common_steps"], [0, 2])
        self.assertFalse(compared["final_iteration_comparable"])
        for review in reviews:
            review["data"].setdefault("diagnostics", {})["predictions_sha256"] = "same-predictions"
        prediction_anomalies = analysis_engine.shared_anomalies(reviews)
        self.assertTrue(any("same prediction hash" in item["fact"] for item in prediction_anomalies))

    def test_segmentation_adapter_excludes_test_split(self):
        result = analyze_segmentation({"sample_metrics": [
            {"split": "validation", "Dice": 0.5, "Precision": 0.4, "Recall": 0.8, "foreground_voxels": 10, "initial_foreground_voxels": 8, "best_foreground_voxels": 10, "initial_Dice": 0.7, "best_Dice": 0.5, "quality_group": "low"},
            {"split": "test", "Dice": 0.99, "Precision": 1.0, "Recall": 1.0, "foreground_voxels": 10},
        ], "diagnostics": {"supervision_coverage": {"C": 0.1}}})
        self.assertEqual(result["aggregates"]["Dice"]["mean"], 0.5)
        self.assertEqual(result["test_rows_excluded_from_decisions"], 1)
        self.assertEqual(result["selection_information"], "train_and_validation_only")
        self.assertIn("prediction foreground expanded while Dice declined", result["facts"])

    def test_repetitive_empty_report_does_not_satisfy_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "state.json").write_text("{}")
            for name in ("analysis_report.md", "ablation_report.md", "hypothesis_report.md", "failure_report.md"):
                (root / name).write_text("analysis " * 100)
            missing = research.contract(root, {"task_type": "research", "experiment_matrix": []})
            self.assertIn("final_report", missing)


class ProcessGroupTests(unittest.TestCase):
    def test_drain_waits_for_codex_descendants(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); time.sleep(30)"],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started = time.monotonic()
        clean = lab.drain_process_group(process.pid, 0.1)
        process.wait(timeout=2)
        self.assertFalse(clean)
        self.assertLess(time.monotonic() - started, 3)


if __name__ == "__main__":
    unittest.main()
