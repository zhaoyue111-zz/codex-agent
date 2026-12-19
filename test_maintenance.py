import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import lab
import maintenance
import paths


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "run"
        self.root.mkdir()
        self.project = self.base / "project"
        self.project.mkdir()
        patcher = patch.object(paths, "DATA_ROOT", self.base / "external-data")
        patcher.start()
        self.addCleanup(patcher.stop)
        lab.write(paths.internal_path(self.root, "config.json"), {
            "project": str(self.project), "codex": "unused", "maintenance_repair_budget": 1,
            "maintenance_max_minutes": 1,
        })
        lab.write(paths.internal_path(self.root, "state.json"), {"phase": "scheduler_fault", "maintenance_repairs": 0})

    def test_candidate_patch_is_isolated_and_not_auto_applied(self):
        before = (paths.SOURCE / "lab.py").read_bytes()

        def fake_codex(candidate, prompt, config, call_dir):
            module = Path(candidate) / "lab.py"
            module.write_text(module.read_text() + "\n# simulated candidate change\n")
            return {"metadata": {"actual_model": "unknown"}}

        completed = subprocess.CompletedProcess(["python"], 0, "simulated", "")
        with patch.object(maintenance, "_invoke_codex", side_effect=fake_codex), patch(
            "maintenance.subprocess.run", return_value=completed
        ):
            result = maintenance.run_repair(self.root, {
                "fingerprint": "a" * 64, "exception_type": "ValueError",
                "message": "simulated scheduler invariant", "traceback": "test traceback",
            })
        self.assertEqual(result["status"], "candidate_ready")
        self.assertFalse(result["auto_applied"])
        self.assertTrue(Path(result["patch"]).is_file())
        self.assertEqual((paths.SOURCE / "lab.py").read_bytes(), before)
        state = lab.read(paths.internal_path(self.root, "state.json"))
        self.assertEqual(state["phase"], "paused")
        self.assertEqual(state["reason"], "maintenance_candidate_ready")

    def test_patch_rejects_changes_outside_agent_code_and_tests(self):
        baseline = self.base / "baseline"
        candidate = self.base / "candidate"
        baseline.mkdir()
        candidate.mkdir()
        (baseline / "AGENT_AUDIT.md").write_text("historical audit\n")
        (candidate / "AGENT_AUDIT.md").write_text("changed audit\n")
        with self.assertRaisesRegex(ValueError, "allowlist"):
            maintenance._patch(baseline, candidate, self.base / "candidate.patch")

    def test_patch_cannot_change_scientific_analysis_or_remove_existing_assertions(self):
        baseline = self.base / "baseline-safe"
        candidate = self.base / "candidate-safe"
        baseline.mkdir()
        candidate.mkdir()
        (baseline / "analysis_engine.py").write_text("def compare(): return 'fixed'\n")
        (candidate / "analysis_engine.py").write_text("def compare(): return 'new standard'\n")
        with self.assertRaisesRegex(ValueError, "allowlist"):
            maintenance._patch(baseline, candidate, self.base / "protected.patch")

        (baseline / "analysis_engine.py").unlink()
        (candidate / "analysis_engine.py").unlink()
        (baseline / "test_contract.py").write_text("def test_contract():\n    assert complete()\n")
        (candidate / "test_contract.py").write_text("def test_contract():\n    pass\n")
        with self.assertRaisesRegex(ValueError, "test assertions"):
            maintenance._patch(baseline, candidate, self.base / "weakened-test.patch")

    def test_repair_budget_is_separate_and_stops_after_limit(self):
        state = lab.read(paths.internal_path(self.root, "state.json"))
        state["maintenance_repairs"] = 1
        lab.write(paths.internal_path(self.root, "state.json"), state)
        result = maintenance.run_repair(self.root, {"fingerprint": "b" * 64})
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertFalse((self.base / "external-data/maintenance").exists())

    def test_network_retry_keeps_each_maintenance_call_record(self):
        lab.write(paths.internal_path(self.root, "config.json"), {
            "project": str(self.project), "codex": "unused", "maintenance_repair_budget": 1,
            "maintenance_max_minutes": 1, "maintenance_quota_wait_seconds": 1,
            "quota_retry_seconds": 1,
        })
        calls = []

        def fake_codex(candidate, prompt, config, call_dir):
            calls.append(Path(call_dir))
            if len(calls) == 1:
                return {"error": "network", "metadata": {"attempt": 1}}
            module = Path(candidate) / "lab.py"
            module.write_text(module.read_text() + "\n# retry candidate\n")
            return {"metadata": {"attempt": 2}}

        completed = subprocess.CompletedProcess(["python"], 0, "simulated", "")
        with patch.object(maintenance, "_invoke_codex", side_effect=fake_codex), patch(
            "maintenance.subprocess.run", return_value=completed
        ), patch.object(maintenance.time, "sleep"):
            result = maintenance.run_repair(self.root, {"fingerprint": "c" * 64, "message": "simulated"})
        self.assertEqual(result["status"], "candidate_ready")
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])
        self.assertTrue((calls[0] / "prompt.txt").is_file())
        self.assertTrue((calls[1] / "prompt.txt").is_file())
        self.assertEqual(len(result["calls"]), 2)

    def test_maintenance_auth_failure_pauses_without_retry_or_apply(self):
        calls = []

        def auth_failure(*_args):
            calls.append(True)
            return {"error": "auth", "detail": "simulated authentication rejection"}

        with patch.object(maintenance, "_invoke_codex", side_effect=auth_failure):
            result = maintenance.run_repair(self.root, {"fingerprint": "d" * 64, "message": "simulated"})
        self.assertEqual(result["status"], "model_failed")
        self.assertEqual(result["error"], "auth")
        self.assertEqual(len(calls), 1)
        self.assertFalse(result["auto_applied"])
        state = lab.read(paths.internal_path(self.root, "state.json"))
        self.assertEqual(state["phase"], "paused")
        self.assertEqual(state["reason"], "maintenance_failed")

    def test_out_of_scope_candidate_is_saved_as_rejected_patch_and_pauses(self):
        def unsafe_candidate(candidate, prompt, config, call_dir):
            target = Path(candidate) / "analysis_engine.py"
            target.write_text(target.read_text() + "\n# must not change evaluation criteria\n")
            return {"metadata": {"actual_model": "unknown"}}

        completed = subprocess.CompletedProcess(["python"], 0, "simulated", "")
        with patch.object(maintenance, "_invoke_codex", side_effect=unsafe_candidate), patch(
            "maintenance.subprocess.run", return_value=completed
        ):
            result = maintenance.run_repair(self.root, {"fingerprint": "e" * 64, "message": "simulated"})
        self.assertEqual(result["status"], "validation_failed")
        self.assertTrue(result["patch"].endswith("candidate-rejected.patch"))
        self.assertTrue(Path(result["patch"]).is_file())
        self.assertIn("analysis_engine.py", result["error"])
        state = lab.read(paths.internal_path(self.root, "state.json"))
        self.assertEqual(state["phase"], "paused")
        self.assertEqual(state["reason"], "maintenance_failed")

    def test_maintenance_quota_wait_budget_exhaustion_pauses(self):
        lab.write(paths.internal_path(self.root, "config.json"), {
            "project": str(self.project), "codex": "unused", "maintenance_repair_budget": 1,
            "maintenance_max_minutes": 1, "maintenance_quota_wait_seconds": 0,
        })
        with patch.object(maintenance, "_invoke_codex", return_value={"error": "quota", "detail": "simulated quota"}) as invoke, patch.object(maintenance.time, "sleep") as sleep:
            result = maintenance.run_repair(self.root, {"fingerprint": "f" * 64, "message": "simulated"})
        invoke.assert_called_once()
        sleep.assert_not_called()
        self.assertEqual(result["status"], "model_failed")
        state = lab.read(paths.internal_path(self.root, "state.json"))
        self.assertEqual(state["phase"], "paused")
        self.assertEqual(state["reason"], "maintenance_failed")


if __name__ == "__main__":
    unittest.main()
