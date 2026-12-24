"""Regression tests for path identity, bounded prompts and recovery edges."""

import concurrent.futures
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import agent
import context_builder
import eventlog
import lab
import migration
import paths
import protocol
import research
import supervisor


class FocusedRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.data = self.base / "data"
        self.project = self.base / "science"
        self.project.mkdir()
        (self.project / "task.md").write_text("Simulated frozen task.\n")
        (self.project / "train.py").write_text("VALUE = 1\n")
        (self.project / "evaluate.py").write_text("pass\n")
        self.patch_paths = patch.multiple(
            paths,
            DATA_ROOT=self.data,
            STATE=self.data,
            PROJECTS=self.data / "projects",
            LEGACY_PROJECTS=self.base / "legacy-none",
        )
        self.patch_paths.start()
        self.addCleanup(self.patch_paths.stop)

    def new_run(self, name="task"):
        project_root = paths.resolve_project(self.project, "Readable Project")
        root = paths.task_run_path(project_root, name, "20261219-101112--regression")
        config_path = lab.HERE / "config.json"
        lab.initialize(root, config_path, self.project, self.project / "task.md")
        config = lab.read(paths.internal_path(root, "config.json"))
        config.update(gpus=[0, 1, 2, 3, 4, 5], min_free_gib=0, max_searches=20)
        lab.write(paths.internal_path(root, "config.json"), config)
        return root, config

    @staticmethod
    def spec(method, variant, display, seed=1):
        return {
            "method": method,
            "variant": variant,
            "seed": seed,
            "hypothesis_id": "H1",
            "params": {"training_budget": 1, "learning_rate": 0.1},
            "dataset_split_hash": "split-hash",
            "initialization_hash": "init-hash",
            "cache_dependencies": [],
            "display_name": display,
        }

    def test_same_slug_and_63_character_labels_never_share_output_directories(self):
        root, config = self.new_run()
        prefix = "x" * 63
        specs = [
            self.spec("MethodA", "VariantA", "Same Name"),
            self.spec("MethodB", "VariantB", "Same Name"),
            self.spec("MethodC", "VariantC", "alpha / beta"),
            self.spec("MethodD", "VariantD", "alpha-beta"),
            self.spec("MethodE", "VariantE", prefix + "-first"),
            self.spec("MethodF", "VariantF", prefix + "-second"),
        ]
        state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        lab.batch(root, state, config, specs)
        jobs = [research.read(Path(folder) / "job.json") for folder in state["folders"]]
        outputs = [Path(job["output_directory"]) for job in jobs]
        artifacts = [Path(job["artifact_directory"]) for job in jobs]
        self.assertEqual(len(outputs), len(set(outputs)))
        self.assertEqual(len(artifacts), len(set(artifacts)))
        for job in jobs:
            stored = research.read(Path(job["output_directory"]) / "job.json")
            self.assertEqual(stored["experiment_id"], job["experiment_id"])
        registry = research.read(paths.internal_path(root, "experiment_registry.json"))
        for job in jobs:
            attempt = registry[job["experiment_id"]]["attempts"][0]
            self.assertEqual(Path(attempt["output_directory"]), Path(job["output_directory"]))
            self.assertEqual(Path(attempt["artifact_directory"]), Path(job["artifact_directory"]))

    def test_concurrent_dispatch_is_idempotent_and_preserves_directory_ownership(self):
        root, config = self.new_run()
        specs = [
            self.spec("ConcurrentA", "VariantA", "Shared readable label"),
            self.spec("ConcurrentB", "VariantB", "Shared readable label"),
        ]
        states = [
            {"round": 0, "searches": 0, "repairs": 0, "history": []}
            for _ in range(2)
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(lab.batch, root, state, dict(config), specs) for state in states]
            outcomes = []
            for future in futures:
                try:
                    future.result()
                    outcomes.append("dispatched")
                except protocol.OutputValidationError:
                    outcomes.append("rejected-active-identity")
        self.assertEqual(sorted(outcomes), ["dispatched", "rejected-active-identity"])
        registry = research.read(paths.internal_path(root, "experiment_registry.json"))
        outputs = [attempt["output_directory"] for row in registry.values() for attempt in row["attempts"]]
        self.assertEqual(len(outputs), len(set(outputs)))
        self.assertEqual(len(registry), 2)
        for state in states:
            for folder in state.get("folders", []):
                job = research.read(Path(folder) / "job.json")
                owner = registry[job["experiment_id"]]["attempts"][0]["owner"]
                self.assertEqual(Path(owner), Path(folder))

    def test_legacy_registry_dispatch_recovery_reuses_job_paths_idempotently(self):
        root, config = self.new_run()
        spec = self.spec("LegacyResume", "StableVariant", "Legacy readable label")
        state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        state_path = paths.internal_path(root, "state.json")
        original_write = lab.write

        def interrupt_after_job_files(path, value):
            if paths.map_internal_file(Path(path)) == state_path:
                raise OSError("simulated crash before dispatch journal cleanup")
            return original_write(path, value)

        with patch("lab.write", side_effect=interrupt_after_job_files):
            with self.assertRaisesRegex(OSError, "simulated crash"):
                lab.batch(root, state, config, [spec])
        journal = paths.internal_path(root, "dispatch.json")
        self.assertTrue(journal.is_file())
        transaction = research.read(journal)
        folder = Path(transaction["base"]) / "job-0"
        old_job = research.read(folder / "job.json")
        output = Path(old_job["output_directory"])
        artifact = Path(old_job["artifact_directory"])
        result_marker = output / "already-published-result.txt"
        result_marker.write_text("keep this output exactly\n")

        registry_path = paths.internal_path(root, "experiment_registry.json")
        registry = research.read(registry_path)
        attempt = registry[old_job["experiment_id"]]["attempts"][0]
        attempt.pop("output_directory")
        attempt.pop("artifact_directory")
        research.write(registry_path, registry)
        (output / ".internal" / "owner.json").unlink()
        (artifact / ".internal" / "owner.json").unlink()

        for _ in range(2):
            with patch("lab.write", side_effect=interrupt_after_job_files):
                with self.assertRaisesRegex(OSError, "simulated crash"):
                    lab.batch(root, state, config, [spec])
            registry = research.read(registry_path)
            attempts = registry[old_job["experiment_id"]]["attempts"]
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0]["owner"], str(folder))
            self.assertEqual(attempts[0]["output_directory"], str(output))
            self.assertEqual(attempts[0]["artifact_directory"], str(artifact))
            self.assertEqual(result_marker.read_text(), "keep this output exactly\n")

        lab.batch(root, state, config, [spec])
        registry = research.read(registry_path)
        self.assertEqual(len(registry[old_job["experiment_id"]]["attempts"]), 1)
        self.assertFalse(journal.exists())
        self.assertEqual(result_marker.read_text(), "keep this output exactly\n")

    def test_retry_with_changed_display_name_keeps_each_attempt_path_immutable(self):
        root, config = self.new_run()
        spec = self.spec("RetryMethod", "StableVariant", "Readable first label")
        first_state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        lab.batch(root, first_state, config, [spec])
        first_job = research.read(Path(first_state["folders"][0]) / "job.json")
        research.Registry(root).finish(first_job["experiment_id"], 1, {"error": "simulated failure"})

        changed_label = dict(spec, display_name="Readable renamed label")
        retry_state = {"round": 1, "searches": 1, "repairs": 0, "history": []}
        lab.batch(root, retry_state, config, [changed_label])
        second_job = research.read(Path(retry_state["folders"][0]) / "job.json")
        registry = research.read(paths.internal_path(root, "experiment_registry.json"))
        attempts = registry[first_job["experiment_id"]]["attempts"]
        self.assertEqual([item["attempt"] for item in attempts], [1, 2])
        self.assertNotEqual(attempts[0]["output_directory"], attempts[1]["output_directory"])
        self.assertNotEqual(attempts[0]["artifact_directory"], attempts[1]["artifact_directory"])
        self.assertEqual(Path(attempts[0]["output_directory"]), Path(first_job["output_directory"]))
        self.assertEqual(Path(attempts[1]["output_directory"]), Path(second_job["output_directory"]))
        self.assertTrue(Path(attempts[0]["output_directory"]).is_dir())
        self.assertTrue(Path(attempts[1]["output_directory"]).is_dir())

    def test_new_layout_completion_uses_current_versioned_reports_and_real_export_flow(self):
        root, config = self.new_run()
        spec = self.spec("Method", "Variant", "Readable final experiment")
        eid = "Method_Variant_seed1"
        config.update(experiment_matrix=[eid], task_type="research", metric="Dice", mode="max")
        state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        lab.batch(root, state, config, [spec])
        call_folder = Path(state["folders"][0])
        job = research.read(call_folder / "job.json")
        output = Path(job["output_directory"])
        output.mkdir(parents=True, exist_ok=True)
        (output / "analysis.json").write_text(json.dumps({
            "actual_config": {
                "method": spec["method"], "seed": spec["seed"],
                "dataset_split_hash": spec["dataset_split_hash"],
                "initialization_hash": spec["initialization_hash"],
                "learning_rate": 0.1, "training_budget": 1,
            },
            "curve": [{"step": 0, "Dice": 0.2}, {"step": 1, "Dice": 0.6}],
            "validation": {"Dice": 0.6}, "checkpoints": {}, "sample_metrics": [],
            "actual_budget": {"optimizer_steps": 1}, "diagnostics": {},
        }))
        validation = output / "validation.json"
        validation.write_text('{"Dice": 0.6}\n')
        review = research.analyze(output, spec, "Dice", "max", execution={
            "stages": ["train", "evaluate"], "codes": {"train": 0, "evaluate": 0},
            "validation": {"Dice": 0.6}, "validation_path": str(validation),
        })
        registry = research.read(paths.internal_path(root, "experiment_registry.json"))
        attempt = registry[eid]["attempts"][0]
        artifact = Path(job["artifact_directory"])
        research.export(output, artifact, spec, job["code_revision"])
        research.Registry(root).finish(eid, job["attempt"], {
            "validation": {"Dice": 0.6}, "research_review": review,
        })

        evidence_paths = {}
        for check in research.CHECKS[1:]:
            path = root / "reports" / f"evidence-{check}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"Simulated evidence for {check}; no real training was run.\n")
            evidence_paths[check] = [path.relative_to(root).as_posix()]
        report_text = (
            "This simulated report records the observed validation result, its limits, "
            "the comparison protocol, the evidence sources, and the unresolved risks. "
            "No real scientific training was performed in this regression test."
        )
        updates = {
            "findings.md": "Confirmed simulated result; no real training was run.",
            "failed_approaches.md": "No failed route is claimed by this simulated regression.",
            "unresolved_questions.md": "Real project execution remains unverified.",
            "next_decisions.md": "Review the simulated evidence paths before using this result.",
            "hypotheses.json": {"H1": {"status": "not_supported", "evidence": evidence_paths["hypothesis_testing"]}},
            "completion_evidence.json": evidence_paths,
            "analysis_report.md": report_text,
            "ablation_report.md": report_text + " Ablation evidence is simulated.",
            "hypothesis_report.md": report_text + " Hypothesis evidence is simulated.",
            "failure_report.md": report_text + " Failure analysis is simulated.",
            "public_artifacts.json": {
                name: {"aggregate_only": True, "contains_sensitive_data": False}
                for name in ("analysis_report.md", "ablation_report.md", "hypothesis_report.md", "failure_report.md")
            },
        }
        research.apply_updates(root, updates)
        research.report(root, config)
        research.export_reports(root)
        research.export_comparison(root)
        self.assertTrue((root / ".internal/memory/current").is_symlink())
        self.assertFalse((root / "analysis_report.md").exists())
        self.assertTrue((root / "reports/analysis_report.md").is_file())
        self.assertEqual(research.contract(root, config), [])

        model_call = paths.internal_dir(root, create=True) / "call-final"
        model_call.mkdir()
        final_state = {
            "folders": [str(model_call)], "session": None, "searches": 1,
            "repairs": 0, "retries": 0, "notes": [], "history": [],
            "round": 1, "completion_followups": 0,
        }
        response = {"analysis": "All simulated contract evidence is present.", "jobs": [], "research_updates": {key: None for key in protocol.UPDATE_FIELDS}}
        lab.consume(root, final_state, config, {"answer": response})
        self.assertEqual(final_state["phase"], "done")
        self.assertEqual(final_state["completion_missing"], [])
        self.assertTrue(attempt["output_directory"])
        lab.report(root, final_state, config)
        readme = (root / "README.md").read_text()
        self.assertIn(Path(job["output_directory"]).relative_to(root).as_posix(), readme)
        self.assertIn(Path(job["artifact_directory"]).relative_to(root).as_posix(), readme)

    def test_export_accepts_nested_finite_metrics_and_checkpoint_record_lists(self):
        root, _ = self.new_run("checkpoint-list-export")
        output = root / "experiments" / "g0" / "attempt-001"
        output.mkdir(parents=True)
        artifact = root / "artifacts" / "g0"
        best = output / "best.ckpt"
        latest = output / "latest.ckpt"
        best.write_bytes(b"best-state")
        latest.write_bytes(b"latest-state")
        best_hash = research.filehash(best)
        latest_hash = research.filehash(latest)
        (output / "analysis.json").write_text(json.dumps({
            "actual_config": {"seed": 42},
            "checkpoints": [
                {"iteration": 0, "metric": 0.34, "path": str(best), "sha256": best_hash},
                {"iteration": 180, "metric": 0.21, "path": str(latest), "sha256": latest_hash},
            ],
        }))
        (output / "validation.json").write_text(json.dumps({
            "metric": "Dice", "split": "Validation44", "best_iteration": 0,
            "best_validation_dice": 0.34,
            "summary": {"mean_dice": 0.34, "hd95": None},
            "nonfinite_summary_fields": ["hd95"],
        }))
        spec = self.spec("G0", "single-dice", "G0 seed42", seed=42)
        research.export(output, artifact, spec, "revision")
        exported = research.read(artifact / "validation.json")
        self.assertEqual(exported["mean_dice"], 0.34)
        self.assertEqual(exported["best_iteration"], 0)
        self.assertNotIn("hd95", exported)
        locations = research.read(artifact / "weight_locations.json")
        self.assertEqual(locations["best"]["sha256"], best_hash)
        self.assertEqual(locations["latest"]["sha256"], latest_hash)
        review = {"data": {"checkpoints": [
            {"path": str(best), "sha256": best_hash},
            {"path": str(latest), "sha256": latest_hash},
        ]}}
        self.assertEqual(research._best_checkpoint_hash(review), best_hash)

    def test_research_report_accepts_checkpoint_record_lists(self):
        root, config = self.new_run("checkpoint-list-report")
        review = {
            "facts": [], "evidence": "analysis.json",
            "summary": {"curve_complete": True, "best_at_initialization": True},
            "data": {
                "curve": [{"step": 0, "Dice": 0.34}],
                "checkpoints": [
                    {"iteration": 0, "path": "/run/best.ckpt", "sha256": "same-best"},
                    {"iteration": 1, "path": "/run/latest.ckpt", "sha256": "latest"},
                ],
            },
        }
        registry = {}
        for experiment_id in ("G0_seed42", "G0_seed43"):
            artifact_directory = root / "artifacts" / experiment_id
            artifact_directory.mkdir(parents=True)
            (artifact_directory / "export_manifest.json").write_text("{}\n")
            registry[experiment_id] = {
                "experiment_id": experiment_id, "status": "succeeded",
                "hypothesis_id": "H0",
                "initialization_hash": "same-best", "attempts": [
                    {"attempt": 1, "status": "succeeded",
                     "artifact_directory": str(artifact_directory),
                     "result": {"research_review": review}}
                ],
            }
        research.write(paths.internal_path(root, "experiment_registry.json"), registry)
        research.report(root, config)
        report_text = paths.internal_path(root, "research_report.md").read_text()
        self.assertIn("All best checkpoint hashes are identical: same-best", report_text)
        self.assertIn("All successful experiments selected their initialization checkpoint as best", report_text)

    def test_recursive_response_schema_closes_every_object(self):
        schema = research.read(lab.HERE / "schema.json")
        stack = [("$", schema)]
        while stack:
            path, node = stack.pop()
            if not isinstance(node, dict):
                continue
            if node.get("type") == "object":
                self.assertIs(node.get("additionalProperties"), False, path)
                self.assertEqual(set(node.get("required", [])), set(node.get("properties", {})), path)
            for name, value in node.items():
                if isinstance(value, dict):
                    stack.append((f"{path}.{name}", value))
                elif isinstance(value, list):
                    stack.extend((f"{path}.{name}[{index}]", item) for index, item in enumerate(value))
        job = self.spec("Method", "Variant", "Readable")
        encoded_job = dict(job, params=json.dumps(job["params"]))
        updates = {key: None for key in protocol.UPDATE_FIELDS}
        updates["hypotheses.json"] = json.dumps({"H1": {"status": "inconclusive", "evidence": ["reports/evidence.md"]}})
        updates["completion_evidence.json"] = json.dumps({"evaluation": ["reports/evidence.md"]})
        updates["public_artifacts.json"] = json.dumps({
            "analysis_report.md": {"aggregate_only": True, "contains_sensitive_data": False}
        })
        normalized = protocol.validate_answer({
            "analysis": "summary", "jobs": [encoded_job], "research_updates": updates,
        })
        self.assertEqual(protocol.validate_answer({
            "analysis": "summary", "jobs": [job],
            "research_updates": {key: None for key in protocol.UPDATE_FIELDS},
        })["jobs"][0]["params"], job["params"])
        self.assertEqual(normalized["jobs"][0]["params"], job["params"])
        self.assertIsInstance(normalized["research_updates"]["hypotheses.json"], dict)
        self.assertIsInstance(normalized["research_updates"]["completion_evidence.json"], dict)
        self.assertIsInstance(normalized["research_updates"]["public_artifacts.json"], dict)

    def test_prompt_budget_counts_the_final_prompt_and_injects_instructions_once(self):
        root, config = self.new_run()
        config["context_budget_chars"] = 18000
        lab.write(paths.internal_path(root, "config.json"), config)
        marker = "UNIQUE_FIXED_TASK_MARKER"
        (root / "task.md").write_text((marker + " fixed constraint.\n") * 120)
        paths.internal_path(root, "task.md").write_text((marker + " fixed constraint.\n") * 120)
        state = {
            "round": 1, "searches": 4, "repairs": 1, "history": [[{"error": "old"}]],
            "folders": [], "session": None, "notes": ["feedback " * 5000],
            "protocol_feedback": [{"path": "jobs[0]", "error": "fix this " * 1000, "allowed": "valid object"}],
        }
        research.apply_updates(root, {
            "findings.md": "CONFIRMED_SOURCE reports/source.md " + "fact " * 2000,
            "failed_approaches.md": "UNVERIFIED failed route " + "route " * 1600,
            "unresolved_questions.md": "UNVERIFIED question " + "question " * 1600,
        })
        lab.prepare(root, state, config)
        prompt = Path(state["folders"][0]) / "prompt.txt"
        text = prompt.read_text()
        record = research.read(Path(state["folders"][0]) / "context_budget.json")
        self.assertLessEqual(len(text), config["context_budget_chars"])
        self.assertEqual(text.count(marker), 120)
        self.assertEqual(record["final_prompt_chars"], len(text))
        self.assertIn("feedback", text)
        self.assertTrue(record["omitted_or_compressed"])

    def test_fixed_prompt_over_budget_reports_insufficient_budget_without_expansion(self):
        root, config = self.new_run()
        config["context_budget_chars"] = 1024
        (root / "task.md").write_text("fixed task " * 3000)
        paths.internal_path(root, "task.md").write_text("fixed task " * 3000)
        state = {
            "round": 1, "searches": 0, "repairs": 0, "history": [],
            "folders": [], "session": None, "notes": [],
        }
        with self.assertRaises(context_builder.ContextBudgetError):
            lab.prepare(root, state, config)
        call_folders = list(paths.internal_dir(root).glob("call-*"))
        self.assertTrue(call_folders)
        self.assertFalse((call_folders[-1] / "prompt.txt").exists())

    def test_context_evidence_path_comes_from_nested_job_directory(self):
        root, config = self.new_run()
        actual = self.base / "specific-output" / "attempt-002"
        actual.mkdir(parents=True)
        research.write(paths.internal_path(root, "experiment_registry.json"), {
            "eid": {
                "experiment_id": "eid", "display_name": "Readable", "identity": {"variant": "V"},
                "identity_hash": "a" * 64, "method": "M", "seed": 1, "hypothesis_id": "H1",
                "status": "failed", "attempts": [{"attempt": 2, "result": {
                    "job": {"output_directory": str(actual)},
                    "research_review": {"summary": {"score": 0.1}},
                }}],
            }
        })
        context, _ = context_builder.ContextBuilder(root, {}, config, "fixed", "Readable").build()
        self.assertIn(str(actual / "analysis.json"), context)

    def test_compressed_memory_keeps_source_path_and_unverified_marker(self):
        root, config = self.new_run()
        config["context_budget_chars"] = 3000
        research.apply_updates(root, {
            "findings.md": "UNVERIFIED source reports/source.md " + "detail " * 2000,
        })
        context, record = context_builder.ContextBuilder(
            root, {}, config, "short fixed task", "source"
        ).build()
        self.assertIn("reports/source.md", context)
        self.assertRegex(context.lower(), "unverified")
        self.assertIn("摘要压缩", " ".join(record["omitted_or_compressed"]))

    def test_nonrecoverable_supervisor_categories_pause_without_spending_budget(self):
        cases = (
            ("auth", "PermissionError", "authentication denied", "scheduler_fault_auth_or_permission"),
            ("disk", "OSError", "No space left on device", "scheduler_fault_disk_full"),
            ("data", "FileNotFoundError", "missing dataset /data/train.csv", "scheduler_fault_missing_research_data"),
            ("stop", "InterruptedError", "scheduler interrupted by user", "scheduler_fault_user_stop"),
        )
        for label, exception_type, message, reason in cases:
            with self.subTest(category=label):
                root = self.base / ("supervised-" + label)
                root.mkdir()
                lab.write(paths.internal_path(root, "config.json"), {
                    "project": str(self.project), "supervisor_restart_budget": 3,
                    "maintenance_repair_budget": 2,
                })
                fault_state = {
                    "phase": "scheduler_fault", "recovery_phase": "ready", "round": 1,
                    "folders": [], "searches": 1, "repairs": 0,
                    "scheduler_fault": {"exception_type": exception_type, "message": message},
                }
                lab.write(paths.internal_path(root, "state.json"), fault_state)
                with patch("supervisor.lab.running", return_value=False), patch("supervisor._restart") as restart, patch("supervisor._maintenance") as maintenance:
                    supervisor.supervise(root, poll_seconds=0)
                restart.assert_not_called()
                maintenance.assert_not_called()
                state = lab.read(paths.internal_path(root, "state.json"))
                budget = research.read(paths.internal_path(root, "supervisor-state.json"), {})
                self.assertEqual((state["phase"], state["reason"]), ("paused", reason))
                self.assertEqual(budget.get("restart_count", 0), 0)

    def test_network_and_quota_faults_wait_before_restart(self):
        cases = (
            ("network", "ConnectionError", "connection reset", {"proxy": {"retry_seconds": 60, "retry_cap": 120}}),
            ("quota", "RuntimeError", "usage limit reached", {"quota_seconds": 300, "quota_grace_seconds": 30, "quota_max_delay_seconds": 60}),
        )
        for category, exception_type, message, settings in cases:
            with self.subTest(category=category):
                root = self.base / ("waiting-" + category)
                root.mkdir()
                lab.write(paths.internal_path(root, "config.json"), {
                    "project": str(self.project), "supervisor_restart_budget": 3, **settings,
                })
                lab.write(paths.internal_path(root, "state.json"), {
                    "phase": "scheduler_fault", "recovery_phase": "ready", "round": 1,
                    "folders": [], "searches": 1, "repairs": 0,
                    "scheduler_fault": {"exception_type": exception_type, "message": message},
                })

                def stop_during_wait(_seconds):
                    paths.internal_path(root, "STOP").touch()

                with patch("supervisor.lab.running", return_value=False), patch("supervisor._restart") as restart, patch("supervisor.time.sleep", side_effect=stop_during_wait):
                    supervisor.supervise(root, poll_seconds=0)
                restart.assert_not_called()
                actions = [json.loads(line)["action"] for line in paths.internal_path(root, "recovery.jsonl").read_text().splitlines()]
                self.assertIn("wait", actions)
                state = lab.read(paths.internal_path(root, "state.json"))
                self.assertGreater(state["retry_at"], 0)

    def test_raw_log_format_is_not_truncated(self):
        body = "raw-output-" + ("中" * 7000)
        rendered = eventlog.format_record({"body": body, "raw": body, "source": "train", "type": "train_output"}, raw=True)
        self.assertIn(body, rendered)
        self.assertNotIn("省略", rendered)

    def test_logs_closes_incremental_readers_when_follow_is_interrupted(self):
        (self.base / "scheduler.log").write_text("")
        created = []
        original = eventlog.IncrementalLineReader

        class TrackingReader(original):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        with patch("agent.eventlog.IncrementalLineReader", TrackingReader), patch("agent.time.sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                agent.logs(self.base, True)
        self.assertTrue(created)
        self.assertTrue(all(reader.closed for reader in created))

    def test_logs_closes_readers_on_normal_exit_and_render_exception(self):
        (self.base / "scheduler.log").write_text("phase=ready\n")
        original = eventlog.IncrementalLineReader
        for fail_render in (False, True):
            created = []

            class TrackingReader(original):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    created.append(self)

            with patch("agent.eventlog.IncrementalLineReader", TrackingReader):
                if fail_render:
                    with patch("agent.eventlog.format_record", side_effect=RuntimeError("render failed")):
                        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "render failed"):
                            agent.logs(self.base, False, color="never")
                else:
                    with contextlib.redirect_stdout(io.StringIO()):
                        agent.logs(self.base, False, color="never")
            self.assertTrue(created)
            self.assertTrue(all(reader.closed for reader in created))


if __name__ == "__main__":
    unittest.main()
