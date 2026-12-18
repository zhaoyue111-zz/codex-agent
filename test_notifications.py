import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import flclash_control as desktop
import mail_notice
import lab


class NotificationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=lab.HERE)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        import paths
        for key, value in (("STATE", self.root/"runtime-state"), ("CONFIG",self.root/"private-config")):
            item = patch.object(paths, key, value)
            item.start()
            self.addCleanup(item.stop)
        env = patch.dict(os.environ, HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        address = self.root / "private-config/mail-to"
        address.parent.mkdir(parents=True)
        address.write_text("lab@example.invalid")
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
            "history": [[{"validation": {"Dice": 0.94}}]],
        }

    @patch("mail_notice.smtplib.SMTP_SSL")
    @patch("lab.subprocess.run")
    def test_terminal_and_retry(self, run, smtp):
        run.return_value = Mock(stdout="queued", stderr="")
        with lab.on_exit(self.root, self.config, self.state):
            pass
        connection = smtp.return_value.__enter__.return_value
        connection.send_message.side_effect = OSError
        with self.assertRaises(OSError):
            mail_notice.flush("mock")
        connection.send_message.side_effect = None
        mail_notice.flush("mock")
        mail_notice.flush("mock")
        self.assertEqual(connection.send_message.call_count, 2)
        message = connection.send_message.call_args.args[0]
        self.assertIn("成功", str(message["Subject"]))
        self.assertIn("0.9400", message.get_content())
        self.assertNotIn(str(self.root), message.get_content())

    @patch("lab.subprocess.run")
    def test_failure_and_wait(self, run):
        self.state.update(phase="waiting", reason="quota")
        with lab.on_exit(self.root, self.config, self.state):
            pass
        run.assert_not_called()
        self.state.update(phase="paused", reason="low_disk")
        with lab.on_exit(self.root, self.config, self.state):
            pass
        run.assert_called_once()
        notice = lab.read(next(mail_notice.directory().glob("*.json")))
        self.assertIn("磁盘空间不足", notice["body"])
        self.assertIn("失败", notice["subject"])

    def test_quota_timeout_summary(self):
        self.state.update(phase="done", reason="quota_timeout")
        notice = mail_notice.summary(self.config, self.state, None)
        self.assertIn("失败", notice["subject"])
        self.assertIn("30 分钟内仍不可用", notice["body"])

    @patch("flclash_control.desktop", return_value=(":1.9", 12345))
    @patch("flclash_control.managed", return_value=False)
    @patch("flclash_control.click")
    def test_manual_protected(self, click, managed, app):
        self.assertEqual(desktop.main("stop"), 4)
        click.assert_not_called()

    def test_managed_exit(self):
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
        ), patch.object(
            desktop, "click"
        ) as click:
            self.assertEqual(desktop.main("stop"), 0)
            click.assert_called_once()

    def test_desktop_start(self):
        with patch.object(
            desktop, "desktop", side_effect=[None, (":1.3", 123)]
        ), patch.object(desktop, "managed", return_value=True), patch.object(
            desktop, "owns_listener", return_value=True
        ), patch.object(
            desktop.subprocess, "run"
        ) as run:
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
