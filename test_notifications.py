import json
import fcntl
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import flclash_control as desktop
import mail_notice
import lab
import paths
import supervisor


class NotificationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config_dir = self.root / "current-private"
        self.legacy_dir = self.root / "legacy-private"
        self.state_dir = self.root / "runtime-state"
        self.config_dir.mkdir(mode=0o700)
        self.legacy_dir.mkdir(mode=0o700)
        for key, value in (("STATE", self.state_dir), ("CONFIG", self.config_dir),
                           ("SOURCE_PRIVATE_CONFIG", self.legacy_dir)):
            item = patch.object(paths, key, value)
            item.start()
            self.addCleanup(item.stop)
        env = patch.dict(os.environ, HOME=str(self.root), CODEX_AGENT_MAIL_DISABLE_DISPATCH="1")
        env.start()
        self.addCleanup(env.stop)
        # The installed legacy recipient remains the only source by default.
        (self.legacy_dir / "mail-to").write_text("lab@example.invalid")
        self.config = {
            "project": "/projects/study",
            "metric": "Dice",
            "mode": "max",
            "target": 0.9,
        }
        self.state = {
            "phase": "done",
            "reason": "target",
            "round": 2,
            "searches": 4,
            "folders": ["/run/call-1"],
            "history": [[{"validation": {"Dice": 0.94}}]],
        }

    @patch("mail_notice.smtplib.SMTP_SSL")
    def test_terminal_event_persists_and_smtp_retry_deduplicates(self, smtp):
        with patch("mail_notice.kick") as kick:
            with lab.on_exit(self.root, self.config, self.state):
                pass
            with lab.on_exit(self.root, self.config, self.state):
                pass
        self.assertEqual(kick.call_count, 2)
        notices = list(mail_notice.directory().glob("*.json"))
        self.assertEqual(len(notices), 1)
        connection = smtp.return_value.__enter__.return_value
        connection.send_message.side_effect = OSError("temporary SMTP failure")
        connection.send_message.return_value = {}
        result = mail_notice.flush("mock", force=True)
        self.assertEqual(result["send_failed"], 1)
        item = json.loads(notices[0].read_text())
        self.assertEqual(item["status"], "send_failed")
        self.assertEqual(item["last_error"], "OSError")
        self.assertEqual(item["last_error_reason"], "temporary SMTP failure")
        connection.send_message.side_effect = None
        result = mail_notice.flush("mock", force=True)
        self.assertEqual(result["smtp_accepted"], 1)
        mail_notice.flush("mock", force=True)
        self.assertEqual(connection.send_message.call_count, 2)
        message = connection.send_message.call_args.args[0]
        self.assertIn("成功", str(message["Subject"]))
        self.assertIn("0.9400", message.get_content())
        self.assertNotIn(str(self.root), message.get_content())
        sent = json.loads(notices[0].read_text())
        self.assertEqual(sent["status"], "smtp_accepted")
        self.assertEqual(sent["status_reason"], "smtp_server_accepted_message")

    def test_wait_and_final_pause_are_persisted_with_wait_eta(self):
        self.state.update(phase="waiting", reason="quota", retry_at=time.time() + 3600)
        with patch("mail_notice.kick") as kick:
            with lab.on_exit(self.root, self.config, self.state):
                pass
            kick.assert_not_called()
            self.assertFalse(mail_notice.directory().exists())
            lab.notify(self.root, self.config, self.state, event_type="waiting")
            self.state.update(phase="paused", reason="low_disk", folders=["/run/call-2"])
            with lab.on_exit(self.root, self.config, self.state):
                pass
        self.assertEqual(kick.call_count, 2)
        notices = [json.loads(path.read_text()) for path in mail_notice.directory().glob("*.json")]
        waiting = next(notice for notice in notices if notice["phase"] == "waiting")
        notice = next(notice for notice in notices if notice["phase"] == "paused")
        self.assertIn("预计下次重试", waiting["body"])
        self.assertIn("等待自动恢复", waiting["subject"])
        self.assertIn("磁盘空间不足", notice["body"])
        self.assertIn("失败", notice["subject"])
        self.assertEqual(notice["status"], "queued")

    def test_same_wait_deduplicates_and_new_retry_time_is_a_new_event(self):
        first = dict(self.state, phase="waiting", reason="network", retry_at=time.time() + 600)
        second = dict(first, retry_at=first["retry_at"] + 600)
        with patch("mail_notice.kick"):
            lab.notify(self.root, self.config, first, event_type="waiting")
            supervisor._notify(self.root, first, self.config, "waiting")
            lab.notify(self.root, self.config, second, event_type="waiting")
        notices = [json.loads(path.read_text()) for path in mail_notice.directory().glob("*.json")]
        self.assertEqual(len(notices), 2)
        self.assertTrue(all("预计下次重试" in notice["body"] for notice in notices))

    def test_concurrent_duplicate_notifications_enqueue_once(self):
        state = dict(self.state, phase="paused", reason="invalid_response_exhausted")
        first_entered = threading.Event()
        release_first = threading.Event()
        original = mail_notice._write_json
        writes = []
        failures = []

        def controlled_write(path, value):
            writes.append(value["id"])
            if len(writes) == 1:
                first_entered.set()
                if not release_first.wait(5):
                    raise RuntimeError("test synchronization failed")
            return original(path, value)

        def produce():
            try:
                mail_notice.enqueue(self.root, self.config, state)
            except Exception as exc:
                failures.append(exc)

        with patch("mail_notice._write_json", side_effect=controlled_write):
            first = threading.Thread(target=produce)
            second = threading.Thread(target=produce)
            first.start()
            self.assertTrue(first_entered.wait(5))
            second.start()
            release_first.set()
            first.join(5)
            second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(list(mail_notice.directory().glob("*.json"))), 1)

    def test_reoccurring_same_failure_after_resume_is_a_new_event(self):
        state = dict(self.state, phase="paused", reason="invalid_response_exhausted")
        with patch("mail_notice.kick"):
            lab.notify(self.root, self.config, state)
            lab.notify(self.root, self.config, {**state, "notification_cycle": "recovered-again"})
        notices = list(mail_notice.directory().glob("*.json"))
        self.assertEqual(len(notices), 2)
        self.assertEqual(
            {json.loads(path.read_text())["reason"] for path in notices},
            {"invalid_response_exhausted"},
        )

    def test_recoverable_scheduler_exception_defers_terminal_notice(self):
        self.state.update(phase="model", reason=None)
        with patch("mail_notice.kick") as kick:
            with self.assertRaisesRegex(RuntimeError, "recoverable"):
                with lab.on_exit(self.root, self.config, self.state):
                    raise RuntimeError("recoverable scheduler fault")
        kick.assert_not_called()
        self.assertFalse(mail_notice.directory().exists())

    def test_legacy_mail_to_fallback_and_current_config_priority(self):
        resolution = mail_notice.address_resolution()
        self.assertEqual(resolution["address"], "lab@example.invalid")
        self.assertEqual(resolution["source"], str((self.legacy_dir / "mail-to").resolve()))
        (self.config_dir / "mail-to").write_text("new@example.invalid")
        resolution = mail_notice.address_resolution()
        self.assertEqual(resolution["address"], "new@example.invalid")
        self.assertTrue(resolution["conflict"])
        self.assertEqual(resolution["source"], str((self.config_dir / "mail-to").resolve()))

    def test_missing_recipient_is_persisted_with_checked_paths(self):
        (self.legacy_dir / "mail-to").unlink()
        self.state.update(phase="paused", reason="model_deadline")
        with patch("mail_notice.kick"):
            lab.notify(self.root, self.config, self.state)
        notice = json.loads(next(mail_notice.directory().glob("*.json")).read_text())
        self.assertEqual(notice["status"], "notification_not_configured")
        self.assertEqual(notice["to"], None)
        self.assertEqual(set(notice["checked_paths"]), {
            str((self.config_dir / "mail-to").resolve()),
            str((self.legacy_dir / "mail-to").resolve()),
        })
        self.assertEqual(mail_notice.status_snapshot()["counts"]["notification_not_configured"], 1)

    def test_retry_without_recipient_records_status_without_keyring_or_smtp(self):
        (self.legacy_dir / "mail-to").unlink()
        mail_notice.enqueue(self.root, self.config,
                            {**self.state, "phase": "paused", "reason": "model_deadline"})
        with patch("mail_notice.keyring") as keyring, patch("mail_notice.smtplib.SMTP_SSL") as smtp:
            output = io.StringIO()
            with patch("sys.stdout", output):
                self.assertEqual(mail_notice.main(["flush", "--force"]), 0)
        keyring.assert_not_called()
        smtp.assert_not_called()
        self.assertIn('"notification_not_configured": 1', output.getvalue())

    def test_detached_dispatcher_retries_after_task_exit_under_singleton_lock(self):
        (self.config_dir / "mail-to").write_text("temporary@example.invalid\n")
        with patch.dict(os.environ, {"CODEX_AGENT_MAIL_DISABLE_DISPATCH": ""}), \
                patch("mail_notice.mail_runtime_python", return_value="/usr/bin/python3"), \
                patch("mail_notice.subprocess.Popen") as popen:
            popen.return_value.pid = 4242
            self.assertEqual(mail_notice.kick(), 4242)
            command = popen.call_args.args[0]
            self.assertEqual(command[0], mail_notice.mail_runtime_python())
            self.assertEqual(command[-2], "dispatch")
            self.assertEqual(len(popen.call_args.kwargs["pass_fds"]), 1)
        with patch("mail_notice.keyring", return_value="mock-secret"), \
                patch("mail_notice.smtplib.SMTP_SSL") as smtp_mock, \
                patch("mail_notice.BASE_BACKOFF_SECONDS", 0.01), \
                patch("mail_notice.MAX_BACKOFF_SECONDS", 0.02), \
                patch("mail_notice.MAX_DISPATCH_SECONDS", 1):
            connection = smtp_mock.return_value.__enter__.return_value
            connection.send_message.side_effect = [OSError("temporary failure"), None]
            notice_path = mail_notice.enqueue(
                self.root, self.config,
                {**self.state, "phase": "paused", "reason": "model_deadline"},
            )
            lock_path = mail_notice.directory() / "dispatcher.lock"
            with lock_path.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch("mail_notice.subprocess.Popen") as duplicate_start:
                    self.assertIsNone(mail_notice.kick())
                    duplicate_start.assert_not_called()
                self.assertTrue(mail_notice.dispatcher_running())
                self.assertEqual(mail_notice.dispatch_worker(lock.fileno()), 0)
        self.assertEqual(connection.send_message.call_count, 2)
        final = json.loads(notice_path.read_text())
        self.assertEqual(final["status"], "smtp_accepted")
        self.assertEqual(final["attempts"], 2)

    def test_mail_status_and_dispatcher_report_the_same_credential_interpreter(self):
        helper_output = json.dumps({"credential_status": "present", "python": "/usr/bin/python3"})
        completed = subprocess.CompletedProcess([], 0, stdout=helper_output, stderr="")
        with patch("mail_notice.mail_runtime_python", return_value="/usr/bin/python3"), \
                patch("mail_notice.sys.executable", "/opt/research/bin/python"), \
                patch("mail_notice.subprocess.run", return_value=completed) as run:
            status = mail_notice.status_snapshot(check_keyring=True)
        self.assertEqual(status["credential_status"], "present")
        self.assertEqual(status["credential_python"], "/usr/bin/python3")
        self.assertEqual(status["dispatcher_python"], "/usr/bin/python3")
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/python3")

    def test_missing_keyring_module_status_includes_module_name(self):
        missing = ModuleNotFoundError("No module named 'gi'", name="gi")
        with patch("mail_notice.keyring", side_effect=missing):
            self.assertEqual(
                mail_notice._credential_status_local(),
                "unavailable:ModuleNotFoundError:gi",
            )

    def test_notification_retry_has_an_independent_attempt_ceiling(self):
        notice = {"attempts": mail_notice.MAX_SEND_ATTEMPTS - 1,
                  "created_epoch": 1000}
        mail_notice._reschedule(notice, "send_failed", "OSError", 1001)
        self.assertEqual(notice["status"], "retry_exhausted")
        self.assertIsNone(notice["next_attempt_at"])
        self.assertEqual(notice["attempts"], mail_notice.MAX_SEND_ATTEMPTS)

    def test_scheduler_and_supervisor_terminal_events_deduplicate(self):
        self.state.update(phase="paused", reason="external_sigkill")
        with patch("mail_notice.kick"):
            lab.notify(self.root, self.config, self.state)
            supervisor._pause(self.root, dict(self.state), "external_sigkill", "SIGKILL without OOM evidence")
        notices = list(mail_notice.directory().glob("*.json"))
        self.assertEqual(len(notices), 1)
        notice = json.loads(notices[0].read_text())
        self.assertEqual(notice["reason"], "external_sigkill")

    def test_keyring_unavailable_becomes_retry_wait_not_scheduler_error(self):
        with patch("mail_notice.keyring", return_value=None):
            with patch("mail_notice.kick"):
                mail_notice.notify_terminal(self.root, self.config,
                                            {**self.state, "phase": "paused", "reason": "model_deadline"})
            result = mail_notice.flush(force=True)
        self.assertEqual(result["send_failed"], 1)
        notice = json.loads(next(mail_notice.directory().glob("*.json")).read_text())
        self.assertEqual(notice["status"], "retry_wait")
        self.assertEqual(notice["last_error"], "keyring_secret_unavailable")

    def test_python_isolated_status_entrypoint_uses_source_module_not_project_cwd(self):
        project = self.root / "research-project"
        project.mkdir()
        (project / "paths.py").write_text("raise RuntimeError('project shadow import')\n")
        isolated_source = self.root / "isolated-source"
        isolated_source.mkdir()
        shutil.copy2(Path(mail_notice.__file__).resolve(), isolated_source / "mail_notice.py")
        shutil.copy2(Path(paths.__file__).resolve(), isolated_source / "paths.py")
        (self.config_dir / "mail-to").write_text("temporary@example.invalid\n")
        env = dict(os.environ, CODEX_AGENT_CONFIG_DIR=str(self.config_dir),
                   CODEX_AGENT_DATA_DIR=str(self.state_dir))
        result = subprocess.run(
            [sys.executable, "-I", str(isolated_source / "mail_notice.py"), "status"],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertTrue(status["recipient_configured"])
        self.assertEqual(status["recipient_source"], str((self.config_dir / "mail-to").resolve()))
        self.assertEqual(status["credential_status"], "not_checked")

    def test_managed_exit_only_stops_claimed_process(self):
        with patch.object(
            desktop, "desktop", return_value=(":1.2", 123456789)
        ), patch.object(desktop, "managed", return_value=True), patch.object(
            desktop, "identity", side_effect=[{"pid": 123456789}, {"pid": 123456789}, None]
        ), patch.object(desktop, "core_identities", return_value=[]), patch.object(
            desktop, "owns_listener", side_effect=[True, False]
        ), patch.object(desktop, "all_core_identities", return_value=[]), patch.object(
            desktop, "port_open", return_value=False
        ), patch.object(
            desktop, "menu", return_value=(None, {"退出": 17})
        ), patch.object(desktop, "click") as click:
            self.assertEqual(desktop.main("stop"), 0)
            click.assert_called_once()

    def test_desktop_start_uses_existing_dbus_application(self):
        with patch.object(
            desktop, "desktop", side_effect=[None, (":1.3", 123)]
        ), patch.object(desktop, "managed", return_value=True), patch.object(
            desktop, "owns_listener", return_value=True
        ), patch.object(desktop.subprocess, "run") as run:
            self.assertEqual(desktop.main("start"), 0)
            self.assertIn(str(desktop.APP), run.call_args.args[0])

    def test_dedicated_start_refuses_manual_gui(self):
        with patch.object(desktop, "desktop", return_value=(":1.5", 4321)), patch.object(
            desktop.subprocess, "run"
        ) as run:
            self.assertEqual(desktop.main("start-dedicated"), 7)
            run.assert_not_called()

    def test_dedicated_start_launches_one_agent_service(self):
        with patch.object(desktop, "desktop", side_effect=[None, (":1.6", 5432)]), patch.object(
            desktop, "port_open", return_value=False
        ), patch.object(desktop, "output", return_value="inactive"), patch.object(
            desktop, "owns_listener", return_value=True
        ), patch.object(desktop.subprocess, "run") as run:
            self.assertEqual(desktop.main("start-dedicated"), 0)
            self.assertEqual(run.call_count, 1)

    @patch("flclash_control.desktop", return_value=(":1.9", 12345))
    @patch("flclash_control.managed", return_value=False)
    @patch("flclash_control.click")
    def test_manual_proxy_protected(self, click, _managed, _app):
        self.assertEqual(desktop.main("stop"), 4)
        click.assert_not_called()

    def test_quota_timeout_summary(self):
        self.state.update(phase="done", reason="quota_timeout")
        notice = mail_notice.summary(self.config, self.state, None)
        self.assertIn("失败", notice["subject"])
        self.assertIn("30 分钟内仍不可用", notice["body"])


if __name__ == "__main__":
    unittest.main()
