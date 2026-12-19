import json
import contextlib
import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import migration
import paths
import research
import lab
import agent


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.data = self.base / "external-data"
        self.project = self.base / "research-project"
        self.project.mkdir()
        (self.project / "train.py").write_text("print('simulated')\n")
        self.snapshots = self.base / "legacy-code-versions"
        self.run = self.base / "legacy-projects" / "project-x" / "run-a"
        self.run.mkdir(parents=True)
        self.patchers = [
            patch.object(paths, "DATA_ROOT", self.data),
            patch.object(paths, "PROJECTS", self.data / "projects"),
        ]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)
        config = {
            "project": str(self.project), "project_slug": "research-project",
            "task_slug": "main-task", "snapshot_store": str(self.snapshots),
            "max_code_file_bytes": 2048, "snapshot_include": [],
        }
        lab.write(self.run / "config.json", config)
        lab.write(self.run / "state.json", {"phase": "paused", "round": 1, "searches": 1, "repairs": 0, "folders": [], "history": []})
        (self.run / "task.md").write_text("simulated task\n")
        (self.run / "README.md").write_text("Legacy reading notes must remain available.\n")
        (self.run / "reports").mkdir()
        (self.run / "reports/status.md").write_text("not verified\n")
        folder = self.run / "round-001/job-0"
        folder.mkdir(parents=True, exist_ok=True)
        snapshot, revision = research.Snapshots(self.snapshots).acquire(
            self.project, str(folder / "src"), config
        )
        (folder / "src").symlink_to(snapshot, target_is_directory=True)
        lab.write(folder / "job.json", {"code_revision": revision, "experiment_id": "Mock_A_seed1"})
        lab.write(self.run / "experiment_registry.json", {
            "Mock_A_seed1": {"code_revision": revision, "attempts": [{"owner": str(folder), "status": "failed"}]}
        })
        (self.run.parent / "current.json").write_text(json.dumps(self.run.name))

    def test_dry_run_is_read_only_and_lists_actions(self):
        before = sorted(str(path.relative_to(self.base)) for path in self.base.rglob("*"))
        plan = migration.plan(self.run)
        after = sorted(str(path.relative_to(self.base)) for path in self.base.rglob("*"))
        self.assertEqual(before, after)
        self.assertFalse(plan["conflicts"])
        self.assertGreater(plan["estimated_bytes"], 0)
        self.assertTrue(plan["snapshot_revisions"])
        self.assertTrue(any("pointer" in action for action in plan["operations"]))
        self.assertFalse((self.run / "round-001/job-0/lock").exists())

    def test_execute_copies_verifies_and_preserves_source(self):
        plan = migration.plan(self.run)
        old_task = (self.run / "task.md").read_text()
        target = migration.execute(plan)
        self.assertTrue(target.is_relative_to(self.data / "projects"))
        self.assertEqual((self.run / "task.md").read_text(), old_task)
        self.assertTrue((target / ".internal/config.json").is_file())
        self.assertTrue((target / "task.md").is_file())
        self.assertIn("experiment-comparison", (target / "README.md").read_text())
        self.assertEqual(
            (target / "reports/migration-original-README.md").read_text(),
            "Legacy reading notes must remain available.\n",
        )
        job_src = target / "round-001/job-0/src"
        self.assertTrue(job_src.is_symlink())
        self.assertTrue(job_src.resolve().is_relative_to(target.parents[2] / "code-versions"))
        self.assertEqual(paths.get_current(target.parents[2]), target)
        revision = next(iter(plan["snapshot_revisions"]))
        index = research.read(target.parents[2] / "code-versions" / "index.json", {})
        owners = index[revision]["owners"]
        self.assertIn(str(target / "round-001/job-0/src"), owners)

    def test_migration_keeps_and_exposes_legacy_logs_without_duplicates(self):
        job_folder = self.run / "round-001" / "job-0"
        call_folder = self.run / "round-001" / "call-001"
        call_folder.mkdir(parents=True)
        lab.write(self.run / "state.json", {
            "phase": "paused", "round": 1, "searches": 1, "repairs": 0,
            "folders": [str(job_folder), str(call_folder)], "history": [],
        })
        (self.run / "scheduler.log").write_text("phase=ready legacy_scheduler_marker\n")
        (job_folder / "train.log").write_text("legacy_train_marker\n")
        (job_folder / "evaluate.log").write_text("legacy_evaluate_marker\n")
        (job_folder / "worker.log").write_text("legacy_worker_marker\n")
        event = {
            "type": "item.completed", "thread_id": "legacy-session",
            "item": {"type": "agent_message", "text": "legacy_codex_marker"},
        }
        (call_folder / "events.jsonl").write_text(json.dumps(event) + "\n")

        target = migration.execute(migration.plan(self.run))
        migrated_job = target / "round-001" / "job-0"
        migrated_call = target / "round-001" / "call-001"
        self.assertTrue((migrated_job / "train.log").is_file())
        self.assertTrue((migrated_call / "events.jsonl").is_file())
        # Two registered paths can be hard links to the same underlying log.
        (migrated_job / "worker.stderr.log").hardlink_to(migrated_job / "worker.log")

        def read_logs(**options):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                agent.logs(target, color="never", **options)
            return output.getvalue()

        default_view = read_logs()
        for marker in (
            "legacy_scheduler_marker", "legacy_train_marker", "legacy_evaluate_marker",
            "legacy_worker_marker", "legacy_codex_marker",
        ):
            self.assertEqual(default_view.count(marker), 1, marker)
        self.assertEqual(len([line for line in default_view.splitlines() if "events.jsonl" in line]), 1)

        for source, marker in (
            ("scheduler", "legacy_scheduler_marker"),
            ("train", "legacy_train_marker"),
            ("evaluate", "legacy_evaluate_marker"),
            ("worker", "legacy_worker_marker"),
            ("codex", "legacy_codex_marker"),
        ):
            self.assertIn(marker, read_logs(source=source))
        self.assertIn("legacy_codex_marker", read_logs(source="codex", raw=True))

        appended = False
        sleeps = 0

        def append_then_interrupt(_seconds):
            nonlocal appended, sleeps
            sleeps += 1
            if not appended:
                with (migrated_job / "train.log").open("a") as stream:
                    stream.write("legacy_follow_append_marker\n")
                appended = True
                return
            raise KeyboardInterrupt

        follow_output = io.StringIO()
        with patch("agent.time.sleep", side_effect=append_then_interrupt):
            with contextlib.redirect_stdout(follow_output), self.assertRaises(KeyboardInterrupt):
                agent.logs(target, True, source="train", color="never")
        self.assertIn("legacy_train_marker", follow_output.getvalue())
        self.assertIn("legacy_follow_append_marker", follow_output.getvalue())

    def test_execute_rechecks_activity_after_plan_before_publishing(self):
        scheduler_lock = paths.internal_path(self.run, "scheduler.lock")
        scheduler_lock.parent.mkdir(parents=True, exist_ok=True)
        scheduler_lock.touch()
        plan = migration.plan(self.run)
        active_scheduler = scheduler_lock.open("a")
        import fcntl
        fcntl.flock(active_scheduler, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaisesRegex(ValueError, "active|running|scheduler"):
                migration.execute(plan)
        finally:
            fcntl.flock(active_scheduler, fcntl.LOCK_UN)
            active_scheduler.close()
        self.assertFalse(Path(plan["target"]).exists())

    def test_execute_rechecks_supervisor_after_plan_before_publishing(self):
        supervisor_lock = paths.internal_path(self.run, "supervisor.lock")
        supervisor_lock.parent.mkdir(parents=True, exist_ok=True)
        supervisor_lock.touch()
        plan = migration.plan(self.run)
        active_supervisor = supervisor_lock.open("a")
        import fcntl
        fcntl.flock(active_supervisor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaisesRegex(ValueError, "supervisor"):
                migration.execute(plan)
        finally:
            fcntl.flock(active_supervisor, fcntl.LOCK_UN)
            active_supervisor.close()
        self.assertFalse(Path(plan["target"]).exists())

    def test_original_task_resume_is_blocked_while_migration_owns_guard(self):
        guard_path = paths.internal_path(self.run, "migration.lock")
        guard_path.touch()
        guard = guard_path.open("a")
        import fcntl
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with patch("lab._run_scheduler") as scheduler:
                lab.run(self.run, True)
            scheduler.assert_not_called()
        finally:
            fcntl.flock(guard, fcntl.LOCK_UN)
            guard.close()

    def test_snapshot_index_merge_serializes_with_concurrent_owner_acquire(self):
        plan = migration.plan(self.run)
        project_target = paths.resolve_project(self.project, plan["project_display"])
        snapshot_target = project_target / "code-versions"
        revision = plan["snapshot_revisions"][0]
        migration._copy_snapshot(plan["snapshot_source"], snapshot_target, revision)
        snapshot_target.mkdir(parents=True, exist_ok=True)
        lab.write(snapshot_target / "index.json", {
            revision: {"owners": ["preexisting-owner"], "bytes": 1, "rebuildable": False}
        })
        target_run = paths.task_run_path(project_target, plan["task_slug"], plan["run_id"])
        index_path = snapshot_target / "index.json"
        reached_merge_read = threading.Event()
        continue_merge = threading.Event()
        acquire_started = threading.Event()
        original_read = migration.research.read

        def controlled_read(path, default=None):
            value = original_read(path, default)
            if (
                Path(path) == index_path
                and threading.current_thread().name == "migration-index-merge"
            ):
                reached_merge_read.set()
                if not continue_merge.wait(3):
                    raise TimeoutError("test did not release snapshot merge")
            return value

        errors = []

        def merge():
            try:
                migration._merge_snapshot_index(plan, snapshot_target, target_run)
            except BaseException as exc:
                errors.append(exc)

        def acquire():
            acquire_started.set()
            try:
                research.Snapshots(snapshot_target).acquire(
                    self.project, "concurrent-acquire-owner", {"min_free_gib": 0}
                )
            except BaseException as exc:
                errors.append(exc)

        with patch("migration.research.read", side_effect=controlled_read):
            first = threading.Thread(target=merge, name="migration-index-merge")
            first.start()
            self.assertTrue(reached_merge_read.wait(2))
            second = threading.Thread(target=acquire, name="snapshot-acquire")
            second.start()
            self.assertTrue(acquire_started.wait(2))
            time.sleep(0.05)
            continue_merge.set()
            first.join(3)
            second.join(3)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        owners = research.read(index_path)[revision]["owners"]
        self.assertIn("preexisting-owner", owners)
        self.assertIn("concurrent-acquire-owner", owners)
        self.assertIn(str(target_run / "round-001/job-0/src"), owners)

    def test_published_interruption_merges_owners_without_losing_existing_refs(self):
        plan = migration.plan(self.run)
        project_target = paths.resolve_project(self.project, plan["project_display"])
        snapshot_target = project_target / "code-versions"
        for revision in plan["snapshot_revisions"]:
            migration._copy_snapshot(plan["snapshot_source"], snapshot_target, revision)
        target = paths.task_run_path(project_target, plan["task_slug"], plan["run_id"])
        staging = target.with_name("." + target.name + ".migration-staging")
        migration._prepare_staging(self.run, staging, target, migration._config(self.run), plan["snapshot_revisions"], self.project)
        progress = target / ".internal/migration-progress.json"
        staging_progress = staging / ".internal/migration-progress.json"
        payload = json.loads(staging_progress.read_text())
        payload["stage"] = "verified"
        lab.write(staging_progress, payload)
        staging.rename(target)  # Simulates a crash after publish, before index merge.
        revision = plan["snapshot_revisions"][0]
        index_path = snapshot_target / "index.json"
        index = research.read(index_path, {})
        index[revision] = {"owners": ["/another/task/round-002/job-0/src"], "bytes": 1, "rebuildable": False}
        lab.write(index_path, index)

        resumed_plan = migration.plan(self.run)
        self.assertTrue(resumed_plan["published_pending_pointer"])
        resumed = migration.execute(resumed_plan)
        self.assertEqual(resumed, target)
        owners = research.read(index_path, {})[revision]["owners"]
        self.assertIn("/another/task/round-002/job-0/src", owners)
        self.assertIn(str(target / "round-001/job-0/src"), owners)

    def test_migration_does_not_replace_a_newer_project_pointer(self):
        plan = migration.plan(self.run)
        project_target = paths.resolve_project(self.project, plan["project_display"])
        newer = paths.task_run_path(project_target, "another-task", "20261219-010101--newer")
        newer.mkdir(parents=True)
        paths.internal_dir(newer, create=True)
        lab.write(paths.internal_path(newer, "state.json"), {"phase": "paused"})
        paths.set_current(project_target, newer, "another-task")
        target = migration.execute(plan)
        self.assertEqual(paths.get_current(project_target), newer)
        self.assertTrue(target.is_dir())

    def test_interrupted_staging_can_resume_without_overwriting_source(self):
        plan = migration.plan(self.run)
        project_target = paths.resolve_project(self.project, plan["project_display"])
        snapshot_target = project_target / "code-versions"
        for revision in plan["snapshot_revisions"]:
            migration._copy_snapshot(plan["snapshot_source"], snapshot_target, revision)
        target = paths.task_run_path(project_target, plan["task_slug"], plan["run_id"])
        staging = target.with_name("." + target.name + ".migration-staging")
        migration._prepare_staging(self.run, staging, target, migration._config(self.run), plan["snapshot_revisions"], self.project)
        resumed_plan = migration.plan(self.run)
        self.assertFalse(resumed_plan["conflicts"])
        resumed = migration.execute(resumed_plan)
        self.assertEqual(resumed, target)
        self.assertTrue((resumed / ".internal/migration-progress.json").is_file())

    def test_staging_verifier_checks_each_path_not_just_matching_hashes(self):
        plan = migration.plan(self.run)
        project_target = paths.resolve_project(self.project, plan["project_display"])
        snapshot_target = project_target / "code-versions"
        for revision in plan["snapshot_revisions"]:
            migration._copy_snapshot(plan["snapshot_source"], snapshot_target, revision)
        target = paths.task_run_path(project_target, plan["task_slug"], plan["run_id"])
        staging = target.with_name("." + target.name + ".migration-staging")
        migration._prepare_staging(self.run, staging, target, migration._config(self.run), plan["snapshot_revisions"], self.project)
        (staging / "reports/status.md").write_text("corrupted staged status\n")
        missing = migration._verify_staging(
            self.run, staging, target, self.project, plan["snapshot_source"]
        )
        self.assertIn("reports/status.md (content mismatch)", missing)

    def test_active_scheduler_blocks_migration(self):
        lock = paths.internal_path(self.run, "scheduler.lock")
        with lock.open("a") as stream:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            plan = migration.plan(self.run)
        self.assertTrue(any("scheduler lock" in item for item in plan["conflicts"]))

    def test_active_worker_blocks_migration_even_if_state_says_paused(self):
        folder = self.run / "round-001" / "job-0"
        folder.mkdir(parents=True, exist_ok=True)
        lock = (folder / "lock").open("a")
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = research.read(self.run / "state.json")
        state.update(phase="paused", folders=[str(folder)])
        lab.write(self.run / "state.json", state)
        plan = migration.plan(self.run)
        lock.close()
        self.assertTrue(any("active worker lock" in item for item in plan["conflicts"]))

    def test_moved_project_requires_an_exact_explicit_mapping(self):
        moved = self.base / "moved-project"
        moved.mkdir()
        (moved / "train.py").write_text("print('moved')\n")
        config = research.read(self.run / "config.json")
        old_project = self.base / "no-longer-mounted-project"
        config["project"] = str(old_project)
        research.write(self.run / "config.json", config)
        with self.assertRaises(FileNotFoundError):
            migration.plan(self.run)
        planned = migration.plan(self.run, project_map=(str(old_project), str(moved)))
        self.assertEqual(planned["project_mapping"]["from"], str(old_project))
        self.assertEqual(planned["project_source"], str(moved.resolve()))


if __name__ == "__main__":
    unittest.main()
