import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import context_builder
import agent
import lab
import paths
import protocol
import research
import storage


UPDATE_FIELDS = (
    "findings.md", "failed_approaches.md", "unresolved_questions.md", "next_decisions.md",
    "hypotheses.json", "completion_evidence.json", "analysis_report.md", "ablation_report.md",
    "hypothesis_report.md", "failure_report.md", "public_artifacts.json",
)


def valid_answer(jobs=None, updates=None):
    return {
        "analysis": "Evidence reviewed; unresolved items remain unverified.",
        "jobs": jobs or [],
        "research_updates": updates or {name: None for name in UPDATE_FIELDS},
    }


class ProtocolAndContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "run"
        self.root.mkdir()
        self.project = Path(self.tmp.name) / "project"
        self.project.mkdir()
        (self.project / "train.py").write_text("print('simulation')\n")

    def test_structured_jobs_and_legacy_string_input_are_normalized(self):
        job = {
            "method": "MockMethod", "variant": "ShortRun", "seed": 4,
            "hypothesis_id": "H1", "params": {"training_budget": 1},
            "dataset_split_hash": "split-hash", "initialization_hash": "init-hash",
            "cache_dependencies": [],
        }
        self.assertEqual(protocol.validate_answer(valid_answer([job]))["jobs"], [job])
        self.assertEqual(protocol.validate_answer(valid_answer([json.dumps(job)]))["jobs"], [job])

    def test_invalid_job_is_returned_to_same_session_before_dispatch_or_budget_change(self):
        call = self.root / "call-001"
        call.mkdir()
        (call / "session.json").write_text('"same-session"')
        state = {
            "folders": [str(call)], "session": None, "searches": 2, "repairs": 0,
            "retries": 0, "notes": [], "history": [], "round": 1,
        }
        config = lab.read(lab.HERE / "config.json")
        invalid = valid_answer([{"method": "", "variant": "bad", "seed": -1}])
        lab.consume(self.root, state, config, {"answer": invalid})
        self.assertEqual(state["phase"], "ready")
        self.assertEqual(state["session"], "same-session")
        self.assertEqual(state["searches"], 2)
        self.assertEqual(state["folders"], [])
        self.assertFalse(paths.internal_path(self.root, "experiment_registry.json").exists())
        self.assertTrue((call / "invalid-response.json").is_file())
        self.assertTrue(paths.internal_path(self.root, "failures.jsonl").is_file())
        issue_paths = {item["path"] for item in state["protocol_feedback"]}
        self.assertIn("jobs[0].method", issue_paths)
        self.assertIn("jobs[0].seed", issue_paths)

    def test_research_updates_validate_as_a_unit_before_commit(self):
        research.initialize_memory(self.root)
        before = research.memory_values(self.root)
        bad = {
            "findings.md": "This must not be partially committed.",
            "hypotheses.json": "not an object",
        }
        with self.assertRaises(protocol.OutputValidationError):
            research.apply_updates(self.root, bad)
        self.assertEqual(research.memory_values(self.root), before)
        self.assertEqual(len(research.memory_history(self.root)), 1)

    def test_memory_rollover_keeps_immutable_history_and_replaces_current_summary(self):
        research.initialize_memory(self.root)
        research.apply_updates(self.root, {"findings.md": "Confirmed: first simulated fact."})
        research.apply_updates(self.root, {"findings.md": "Confirmed: revised concise fact."})
        self.assertIn("revised concise", research.memory(self.root)["findings.md"])
        self.assertNotIn("first simulated", research.memory(self.root)["findings.md"])
        history = research.memory_history(self.root)
        self.assertEqual(len(history), 3)
        self.assertIn("findings.md", history[-1]["changed_fields"])

    def test_context_summary_stays_within_budget_and_preserves_evidence_sources(self):
        research.write(self.root / "findings.md", "Confirmed source: reports/evidence.md. " + "fact " * 3000)
        research.write(self.root / "failed_approaches.md", "Failed route: " + "route " * 3000)
        research.write(self.root / "unresolved_questions.md", "Unknown: " + "question " * 1000)
        research.initialize_memory(self.root)
        registry = {}
        for index in range(100):
            eid = f"Mock_V{index}_seed1"
            registry[eid] = {
                "experiment_id": eid,
                "display_name": f"Mock / Variant {index} / seed 1",
                "method": "Mock",
                "seed": 1,
                "hypothesis_id": "H1",
                "status": "succeeded",
                "metrics": {"score": 0.5},
                "identity_hash": f"sha-{index}",
                "identity": {"variant": f"V{index}"},
                "attempts": [{"attempt": 1, "finished_at": index, "result": {
                    "research_review": {"summary": {"score": 0.5}, "evidence": "experiments/Mock/analysis_review.json", "data": {"curve": list(range(10000))}}
                }}],
            }
        research.write(paths.internal_path(self.root, "experiment_registry.json"), registry)
        config = lab.read(lab.HERE / "config.json") | {"context_budget_chars": 3500}
        context, record = context_builder.ContextBuilder(
            self.root,
            {"round": 1, "searches": 2, "repairs": 0},
            config,
            "FROZEN TASK: never change the validation split.",
            question="Variant 99 evidence",
        ).build()
        self.assertLessEqual(len(context), record["budget_chars"])
        self.assertIn("FROZEN TASK", context)
        self.assertIn("evidence_paths", context)
        self.assertNotIn('"curve"', context)
        self.assertEqual(record["registry_entries"], 100)
        self.assertTrue(record["omitted_or_compressed"])

    def test_session_rollover_can_use_context_or_legacy_round_policy(self):
        state = {"session": "session-1", "round": 1, "session_started_round": 0, "context_chars": 3000}
        self.assertTrue(lab.session_rollover_due(state, {
            "session_rollover_policy": "rounds_or_context_budget",
            "session_rollover_rounds": 10, "session_rollover_context_chars": 2500,
        }))
        self.assertFalse(lab.session_rollover_due(state, {
            "session_rollover_policy": "rounds", "session_rollover_rounds": 10,
            "session_rollover_context_chars": 2500,
        }))
        self.assertTrue(lab.session_rollover_due(state, {
            "session_rollover_policy": "rounds", "session_rollover_rounds": 1,
        }))


class ExternalLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.projects = self.base / "data" / "projects"
        patcher = patch.multiple(paths, DATA_ROOT=self.base / "data", STATE=self.base / "data", PROJECTS=self.projects, LEGACY_PROJECTS=self.base / "none")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.source = self.base / "scientific-project"
        self.source.mkdir()
        (self.source / "task.md").write_text("Simulated task.\n")
        (self.source / "train.py").write_text("SOURCE_VERSION = 1\n")
        (self.source / "evaluate.py").write_text("pass\n")

    def _new_run(self, data_project, task="method-study"):
        run = paths.task_run_path(data_project, task)
        lab.initialize(run, lab.HERE / "config.json", self.source, self.source / "task.md")
        return run

    def _job(self):
        return {
            "method": "MockMethod", "variant": "ReadableVariant", "seed": 7,
            "hypothesis_id": "H1", "params": {"training_budget": 1},
            "dataset_split_hash": "split-hash", "initialization_hash": "init-hash",
            "cache_dependencies": [],
        }

    def test_new_layout_is_external_and_snapshot_store_is_shared_then_content_addressed(self):
        data_project = paths.resolve_project(self.source, "Readable Project")
        first = self._new_run(data_project)
        first_config = lab.read(paths.internal_path(first, "config.json"))
        snapshot_store = Path(first_config["snapshot_store"])
        self.assertEqual(snapshot_store, data_project / "code-versions")
        self.assertFalse(first.resolve().is_relative_to(paths.SOURCE))
        self.assertTrue((first / ".internal").is_dir())
        self.assertTrue((first / "README.md").is_file())
        self.assertTrue((first / "reports").is_dir())
        self.assertTrue((first / "experiments").is_dir())

        first_state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        lab.batch(first, first_state, first_config, [self._job()])
        first_job = research.read(Path(first_state["folders"][0]) / "job.json")
        first_revision = first_job["code_revision"]

        second = self._new_run(data_project)
        second_config = lab.read(paths.internal_path(second, "config.json"))
        second_state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        lab.batch(second, second_state, second_config, [self._job()])
        second_job = research.read(Path(second_state["folders"][0]) / "job.json")
        self.assertEqual(second_job["code_revision"], first_revision)
        first_src = Path(first_state["folders"][0]) / "src"
        second_src = Path(second_state["folders"][0]) / "src"
        self.assertEqual(first_src.resolve(), second_src.resolve())
        self.assertTrue((data_project / "project.json").is_file())
        self.assertTrue((data_project / "current.json").exists() is False)

        (self.source / "train.py").write_text("SOURCE_VERSION = 2\n")
        third = self._new_run(data_project)
        third_config = lab.read(paths.internal_path(third, "config.json"))
        third_state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        lab.batch(third, third_state, third_config, [self._job()])
        third_job = research.read(Path(third_state["folders"][0]) / "job.json")
        self.assertNotEqual(third_job["code_revision"], first_revision)
        self.assertTrue((data_project / "code-versions" / first_revision).is_dir())

    def test_same_readable_project_name_with_distinct_sources_never_shares_identity(self):
        left = paths.resolve_project(self.source, "same-name")
        other = self.base / "another-source"
        other.mkdir()
        right = paths.resolve_project(other, "same-name")
        self.assertNotEqual(left, right)
        self.assertNotEqual(
            research.read(left / "project.json")["project_id"],
            research.read(right / "project.json")["project_id"],
        )

    def test_project_runtime_root_cannot_be_created_inside_agent_source(self):
        with patch.object(paths, "PROJECTS", paths.SOURCE / "runtime-data-test"):
            with self.assertRaisesRegex(ValueError, "outside the Agent source tree"):
                paths.resolve_project(self.source, "unsafe")

    def test_initialize_rejects_agent_source_tree_and_location_is_read_only(self):
        proposed = paths.SOURCE / "simulated-run-that-must-not-exist"
        with self.assertRaisesRegex(ValueError, "outside the Agent source tree"):
            lab.initialize(proposed, lab.HERE / "config.json", self.source, self.source / "task.md")
        with patch.object(paths, "PROJECTS", self.base / "data" / "projects"):
            resolved = agent.location(self.source)
            self.assertFalse(resolved.exists())

    def test_project_option_snapshot_store_is_not_overridden(self):
        data_project = paths.resolve_project(self.source)
        chosen = self.base / "explicit-snapshots"
        options = self.source / "codex-agent.yaml"
        options.write_text(f"snapshot_store: {chosen}\n")
        run = paths.task_run_path(data_project, "explicit-store")
        lab.initialize(run, lab.HERE / "config.json", self.source, self.source / "task.md", options)
        config = lab.read(paths.internal_path(run, "config.json"))
        self.assertEqual(Path(config["snapshot_store"]), chosen)
        state = {"round": 0, "searches": 0, "repairs": 0, "history": []}
        lab.batch(run, state, config, [self._job()])
        job = research.read(Path(state["folders"][0]) / "job.json")
        self.assertTrue((chosen / job["code_revision"]).is_dir())
        row = storage.snapshot_rows(run)
        self.assertTrue(any(item["revision"] == job["code_revision"] for item in row))

    def test_legacy_hash_project_location_remains_readable(self):
        with patch.object(paths, "LEGACY_PROJECTS", self.base / "legacy"), patch.object(paths, "PROJECTS", self.base / "new-projects"):
            legacy = paths.legacy_project(self.source)
            run = legacy / "old-run"
            run.mkdir(parents=True)
            (legacy / "current.json").write_text(json.dumps("old-run"))
            self.assertEqual(agent.location(self.source), legacy)


if __name__ == "__main__":
    unittest.main()
