import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import lab
import paths
import mail_notice
import supervisor


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "run"
        self.root.mkdir()
        self.project = Path(self.tmp.name) / "project"
        self.project.mkdir()
        config_dir = Path(self.tmp.name) / "private-config"
        legacy_private = Path(self.tmp.name) / "legacy-private"
        config_dir.mkdir(mode=0o700)
        legacy_private.mkdir(mode=0o700)
        (config_dir / "mail-to").write_text("simulated@example.invalid\n")
        for key, value in (("CONFIG", config_dir), ("SOURCE_PRIVATE_CONFIG", legacy_private)):
            item = patch.object(paths, key, value)
            item.start()
            self.addCleanup(item.stop)
        state_patch = patch.object(paths, "STATE", self.root / "data")
        state_patch.start()
        self.addCleanup(state_patch.stop)
        kick_patch = patch.object(mail_notice, "kick")
        kick_patch.start()
        self.addCleanup(kick_patch.stop)
        lab.write(paths.internal_path(self.root, "config.json"), {"project": str(self.project), "supervisor_restart_budget": 2})
        lab.write(paths.internal_path(self.root, "state.json"), {
            "phase": "scheduler_fault", "recovery_phase": "ready", "round": 2,
            "searches": 1, "repairs": 0, "folders": [],
            "scheduler_fault": {"exception_type": "ValueError", "message": "simulated dispatcher fault", "phase": "ready"},
        })

    def test_reconciliation_restarts_once_then_honors_stop(self):
        sleeps = 0

        def stop_after_restart(_seconds):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                paths.internal_path(self.root, "STOP").touch()

        with patch("supervisor.lab.running", return_value=False), patch("supervisor._restart", return_value=4321) as restart, patch("supervisor.time.sleep", side_effect=stop_after_restart):
            supervisor.supervise(self.root, poll_seconds=0)
        restart.assert_called_once()
        event = json.loads(paths.internal_path(self.root, "recovery.jsonl").read_text().splitlines()[0])
        self.assertEqual(event["action"], "restart")
        self.assertEqual(event["phase"], "ready")

    def test_repeated_fingerprint_fuses(self):
        fingerprint = supervisor._fingerprint(lab.read(paths.internal_path(self.root, "state.json")))
        lab.write(paths.internal_path(self.root, "supervisor-state.json"), {"restart_count": 1, "fingerprints": [fingerprint]})
        with patch("supervisor.lab.running", return_value=False):
            supervisor.supervise(self.root, poll_seconds=0)
        state = lab.read(paths.internal_path(self.root, "state.json"))
        self.assertEqual(state["reason"], "scheduler_fault_fused")
        self.assertEqual(state["phase"], "paused")

    def test_user_stop_prevents_restart(self):
        paths.internal_path(self.root, "STOP").touch()
        with patch("supervisor._restart") as restart:
            supervisor.supervise(self.root, poll_seconds=0)
        restart.assert_not_called()

    def test_active_worker_lock_prevents_restart(self):
        folder = Path(self.tmp.name) / "round/job-0"
        folder.mkdir(parents=True)
        lock_path = folder / "lock"
        lock = lock_path.open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = lab.read(paths.internal_path(self.root, "state.json"))
        state.update(phase="batch", folders=[str(folder)])
        lab.write(paths.internal_path(self.root, "state.json"), state)
        with patch("supervisor.lab.running", return_value=False), patch("supervisor._restart") as restart, patch("supervisor.time.sleep", side_effect=lambda _: paths.internal_path(self.root, "STOP").touch()):
            supervisor.supervise(self.root, poll_seconds=0)
        lock.close()
        restart.assert_not_called()

    def test_fault_record_contains_state_code_and_log_references(self):
        folder = Path(self.tmp.name) / "round/job-0"
        folder.mkdir(parents=True)
        lab.write(folder / "job.json", {"code_revision": "a" * 64})
        state = lab.read(paths.internal_path(self.root, "state.json"))
        state.update(phase="batch", folders=[str(folder)])
        lab.record_scheduler_fault(self.root, state, ValueError("dispatch invariant"))
        record = json.loads(paths.internal_path(self.root, "failures.jsonl").read_text())
        self.assertEqual(record["exception_type"], "ValueError")
        self.assertEqual(record["code_revision"], "a" * 64)
        self.assertTrue(record["traceback"])
        self.assertIn("scheduler.log", record["log_refs"][0])

    def test_network_and_quota_faults_reuse_bounded_wait_settings(self):
        network_state = {"retries": 1}
        network_config = {"proxy": {"retry_seconds": 20, "retry_cap": 90}}
        self.assertEqual(supervisor._retry_deadline(network_state, network_config, "network", 100), 140)
        self.assertEqual(network_state["retries"], 2)

        quota_state = {}
        quota_config = {
            "quota_seconds": 3600, "quota_grace_seconds": 30,
            "quota_max_delay_seconds": 120,
        }
        self.assertEqual(supervisor._retry_deadline(quota_state, quota_config, "quota", 100), 3730)
        self.assertEqual(quota_state["quota_deadline_at"], 3820)


if __name__ == "__main__":
    unittest.main()
