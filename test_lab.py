import json
import contextlib
import io
import os
import fcntl
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import lab


class LabTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "run"
        import paths
        state_patch = patch.object(paths, "STATE", self.base / "runtime-state")
        state_patch.start()
        self.addCleanup(state_patch.stop)
        self.config_dir = self.base / "private-config"
        self.config_dir.mkdir(mode=0o700)
        (self.config_dir / "mail-to").write_text("simulated@example.invalid\n")
        legacy_private = self.base / "legacy-private"
        legacy_private.mkdir(mode=0o700)
        for key, value in (("CONFIG", self.config_dir), ("SOURCE_PRIVATE_CONFIG", legacy_private)):
            item = patch.object(paths, key, value)
            item.start()
            self.addCleanup(item.stop)
        env_patch = patch.dict(os.environ, CODEX_LAB_HOME=str(self.base),
                               CODEX_AGENT_CONFIG_DIR=str(self.config_dir))
        env_patch.start()
        self.addCleanup(env_patch.stop)
        paths.STATE.mkdir()
        project = self.base / "project"
        shutil.copytree(lab.HERE / "tests", project)
        fake = project / "fake.py"
        fake.chmod(0o700)
        for name in ("task.md", "AGENTS.md"):
            (project / name).write_text("TESTTASK")
        self.config = lab.read(lab.HERE / "config.json")
        self.config.update(project=str(project), codex=str(fake), patience=2, task_type="optimization")
        self.events = self.base / "events"

    def cli(self, action, background=False):
        path = self.base / "config.json"
        lab.write(path, self.config)
        command = [
            sys.executable,
            str(lab.HERE / "lab.py"),
            action,
            str(self.root),
            "--config",
            str(path),
        ]
        env = dict(
            os.environ, HOME=str(self.base), CODEX_LAB_HOME=str(self.base), ALL_PROXY="invalid", https_proxy="invalid",
            CODEX_AGENT_MAIL_DISABLE_DISPATCH="1", CODEX_AGENT_CONFIG_DIR=str(self.config_dir),
        )
        if background:
            return subprocess.Popen(command, env=env)
        return subprocess.check_output(command, timeout=12, env=env)

    def wait_for(self, condition):
        for attempt in range(250):
            if condition():
                return
            time.sleep(0.02)
        self.fail("timeout")

    def state(self):
        return lab.read(self.root / "state.json")

    def test_crash_and_repair(self):
        process = self.cli("start", True)
        self.wait_for(
            lambda: self.events.exists() and "start" in self.events.read_text()
        )
        process.kill()
        process.wait()
        with (self.base / "runtime-state/gate").open("a") as gate:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.cli("resume")
        state = json.loads(self.cli("status"))
        self.assertEqual(state["reason"], "completion_incomplete")
        self.assertEqual(state["repairs"], 1)
        self.assertEqual(state["searches"], 3)
        self.assertEqual(state["history"][0][0]["codes"], {"train": 17})
        self.assertEqual(state["history"][0][0]["error"], "cuda_oom")
        self.assertIn("0.95", (self.root / "report.md").read_text())
        timeline = [line.split()[0] for line in self.events.read_text().splitlines()]
        self.assertCountEqual(timeline[1:3], ["start0", "start1"])
        self.assertEqual(
            timeline[:1] + timeline[3:],
            ["model", "end1", "model", "start0", "end0", "model"],
        )

    def test_stop_and_cap(self):
        self.config.update(max_repairs=0)
        process = self.cli("start", True)
        self.wait_for(
            lambda: self.events.exists() and "start" in self.events.read_text()
        )
        self.cli("stop")
        self.assertEqual(process.wait(timeout=6), 0)
        self.assertEqual(self.events.read_text().count("model"), 1)
        self.cli("resume")
        self.assertEqual(self.state()["reason"], "completion_incomplete")

    def test_quota_restart(self):
        (self.base / "fault").write_text("usage limit reached")
        process = self.cli("start", True)
        self.wait_for(
            lambda: (self.root / "state.json").exists()
            and self.state()["phase"] == "waiting"
        )
        process.kill()
        process.wait()
        state = self.state()
        self.assertAlmostEqual(state["retry_at"] - time.time(), 800, delta=4)
        process = self.cli("resume", True)
        time.sleep(0.25)
        self.assertIsNone(process.poll())
        self.assertEqual(self.events.read_text().count("model"), 1)
        process.kill()
        process.wait()
        state = self.state()
        state.update(
            retry_at=time.time() + 0.15,
            quota_deadline_at=time.time() + 0.15,
            quota_timeout_pending=True,
        )
        lab.write(self.root / "state.json", state)
        self.cli("resume")
        self.assertEqual(self.state()["reason"], "completion_incomplete")
        self.assertEqual(self.state()["phase"], "paused")
        self.assertEqual(self.events.read_text().count("model"), 1)

    def test_quota_retry_schedule(self):
        state = {"phase": "model", "retries": 0}
        with patch("lab.time.time", return_value=1_000):
            lab.wait_after_quota(
                state, self.config, {"error": "quota", "retry_at": 19_000}
            )
        self.assertEqual(state["retry_at"], 19_300)
        self.assertEqual(state["quota_deadline_at"], 20_800)
        with patch("lab.time.time", return_value=19_301):
            lab.wait_after_quota(state, self.config, {"error": "quota"})
        self.assertEqual(state["retry_at"], 19_901)
        with patch("lab.time.time", return_value=19_902):
            lab.wait_after_quota(state, self.config, {"error": "quota"})
        self.assertEqual(state["retry_at"], 20_502)
        with patch("lab.time.time", return_value=20_503):
            lab.wait_after_quota(state, self.config, {"error": "quota"})
        self.assertEqual(state["retry_at"], 20_800)
        self.assertTrue(state["quota_timeout_pending"])

    def test_auth_pause(self):
        (self.base / "fault").write_text("unauthorized")
        self.cli("start")
        self.assertEqual(self.state()["reason"], "auth")
        self.assertEqual(self.state()["phase"], "paused")

    def test_invalid_json_schema_pauses_without_repair_or_quota_wait(self):
        root = self.base / "schema-error-run"
        root.mkdir()
        folder = root / "call-001"
        folder.mkdir()
        (folder / "prompt.txt").write_text("schema smoke fixture\n")
        (self.base / "research-project").mkdir()
        detail = json.dumps({
            "error": {
                "code": "invalid_json_schema",
                "param": "text.format.schema",
                "path": "$.jobs.items.properties.supplemental.properties.selection_split",
            },
            "message": "Invalid JSON schema",
        })
        event = json.dumps({"type": "error", **json.loads(detail)})
        script = (
            "import sys; "
            f"print({event!r}); "
            f"sys.stderr.write({(detail + chr(10))!r}); "
            "sys.exit(2)"
        )
        config = {
            "project": str(self.base / "research-project"),
            "model_seconds": 5,
            "reasoning_effort": "medium",
        }
        model_state = {
            "session": None,
            "codex_capabilities": {"version": "fixture", "exec_help": "--output-schema"},
        }
        with patch(
            "lab.codex_command",
            return_value=([sys.executable, "-c", script], "fixture-model"),
        ):
            result = lab.model(folder, config, model_state, [], {})
        self.assertEqual(result["error"], "configuration")
        self.assertIn("text.format.schema", result["detail"])
        self.assertIn("selection_split", result["detail"])

        state = {
            "phase": "model", "folders": [str(folder)], "session": None,
            "retries": 2, "response_repairs": 1, "notes": [],
            "retry_at": time.time() + 3600, "quota_timeout_pending": True,
        }
        with (
            contextlib.redirect_stderr(io.StringIO()),
            patch("lab._queue_response_correction") as correction,
            patch("lab.wait_after_quota") as quota_wait,
        ):
            lab.consume(root, state, config, result)
        self.assertEqual(state["phase"], "paused")
        self.assertEqual(state["reason"], "agent_configuration_error")
        self.assertEqual(state["retries"], 2)
        self.assertEqual(state["response_repairs"], 1)
        self.assertIn("text.format.schema", state["pause_detail"])
        self.assertIn("selection_split", state["pause_detail"])
        self.assertNotIn("retry_at", state)
        self.assertNotIn("quota_timeout_pending", state)
        self.assertNotIn("protocol_feedback", state)
        correction.assert_not_called()
        quota_wait.assert_not_called()

    def test_classification(self):
        self.assertEqual(lab.command_error("connection timed out"), "network")
        self.assertEqual(lab.command_error("invalid data"), "code_bug")
        self.assertEqual(lab.command_error("invalid_json_schema at text.format.schema"), "configuration")
        self.assertEqual(lab.command_error("request schema is invalid; param=text.format.schema"), "configuration")
        self.assertEqual(lab.command_error("schema is invalid"), "configuration")
        self.assertAlmostEqual(
            lab.reset_time("unknown", 3600) - time.time(), 3600, delta=1
        )
        self.assertEqual(
            lab.limit(dict(history=[], round=5, searches=5), self.config), "round_limit"
        )
        self.assertEqual(
            lab.limit(dict(history=[], round=4, searches=8), self.config),
            "search_limit",
        )
        legacy = self.config.copy()
        legacy["quota_seconds"] = 21600
        for key in (
            "quota_grace_seconds",
            "quota_retry_seconds",
            "quota_max_delay_seconds",
        ):
            legacy.pop(key)
        lab.validate_config(legacy)
        self.assertEqual(legacy["quota_seconds"], 18000)
        self.assertEqual(legacy["quota_grace_seconds"], 300)

    def test_model_timeout(self):
        self.config.update(model_seconds=1)
        (self.base / "fault").write_text("sleep")
        self.cli("start")
        self.assertEqual(self.state()["reason"], "model_deadline")
        self.assertEqual(self.state()["round"], 0)

    def test_cross_run_gate(self):
        (self.base / "fault").write_text("unauthorized")
        with (self.base / "runtime-state/gate").open("a") as gate:
            fcntl.flock(gate, fcntl.LOCK_SH)
            process = self.cli("start", True)
            self.wait_for(
                lambda: (self.root / "state.json").exists()
                and self.state()["phase"] == "model"
            )
            time.sleep(0.2)
            self.assertFalse(self.events.exists())
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertEqual(self.state()["reason"], "auth")
