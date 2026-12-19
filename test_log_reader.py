import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
import eventlog


class LogReaderRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "scheduler.log").write_text("")
        self.calls = self.root / "call-001"
        self.calls.mkdir()

    def test_large_single_agent_message_is_not_lost_by_initial_tail(self):
        message = "科研结论 " + ("证据 " * 4000)
        event = {"type": "item.completed", "item": {"type": "agent_message", "text": message}}
        (self.calls / "events.jsonl").write_text(json.dumps(event, ensure_ascii=False) + "\n")

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            agent.logs(self.root, False)

        self.assertIn(message, output.getvalue())

    def test_follow_keeps_incomplete_jsonl_line_until_completed(self):
        event = {"type": "item.completed", "item": {"type": "agent_message", "text": "中文消息完整保留"}}
        encoded = (json.dumps(event, ensure_ascii=False) + "\n").encode()
        path = self.calls / "events.jsonl"
        path.write_bytes(encoded[:23])
        sleeps = 0

        def append_then_stop(_seconds):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                with path.open("ab") as stream:
                    stream.write(encoded[23:])
            else:
                raise RuntimeError("stop follow test")

        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch("agent.time.sleep", side_effect=append_then_stop):
            with self.assertRaisesRegex(RuntimeError, "stop follow test"):
                agent.logs(self.root, True)

        self.assertIn("中文消息完整保留", output.getvalue())

    def test_incremental_reader_preserves_utf8_across_byte_chunks(self):
        path = self.calls / "events.jsonl"
        encoded = '{"type":"item.completed","item":{"type":"agent_message","text":"跨块中文"}}\n'.encode()
        split = encoded.index("中文".encode()) + 1
        path.write_bytes(encoded[:split])
        reader = eventlog.IncrementalLineReader(path, tail=10)
        self.addCleanup(reader.close)
        self.assertEqual(reader.initial(), [])
        self.assertEqual(reader.poll(), [])
        with path.open("ab") as stream:
            stream.write(encoded[split:])
        record = reader.poll()
        self.assertEqual(len(record), 1)
        normalized = eventlog.normalize_jsonl(record[0], source="codex", task="task", path=path, seq=0)
        self.assertEqual(normalized["body"], "跨块中文")

    def test_rotation_drains_old_file_then_reads_recreated_file(self):
        path = self.root / "scheduler.log"
        path.write_text("old-1\n")
        reader = eventlog.IncrementalLineReader(path, tail=10)
        self.addCleanup(reader.close)
        self.assertEqual(reader.initial(), [b"old-1"])
        rotated = path.with_suffix(".log.1")
        path.rename(rotated)
        with rotated.open("a") as stream:
            stream.write("old-2\n")
        path.write_text("new-1\n")
        self.assertEqual(reader.poll(), [b"old-2", b"new-1"])

    def test_in_place_truncation_and_rewrite_restarts_at_new_file(self):
        path = self.root / "scheduler.log"
        path.write_text("first-record-long\n")
        reader = eventlog.IncrementalLineReader(path, tail=10)
        self.addCleanup(reader.close)
        reader.initial()
        path.write_text("new\n")
        self.assertEqual(reader.poll(), [b"new"])

    def test_in_place_rewrite_larger_than_old_offset_is_detected(self):
        path = self.root / "scheduler.log"
        path.write_text("old record\n")
        reader = eventlog.IncrementalLineReader(path, tail=10)
        self.addCleanup(reader.close)
        self.assertEqual(reader.initial(), [b"old record"])
        path.write_text("replacement record is longer than old record\n")
        self.assertEqual(reader.poll(), [b"replacement record is longer than old record"])

    def test_incremental_reader_supports_context_manager_close(self):
        path = self.calls / "events.jsonl"
        path.write_text("one\n")
        with eventlog.IncrementalLineReader(path, tail=10) as reader:
            self.assertEqual(reader.initial(), [b"one"])
            self.assertFalse(reader.closed)
        self.assertTrue(reader.closed)

    def test_structured_final_message_displays_analysis_and_retains_raw_json(self):
        answer = json.dumps({"analysis": "可读的中文分析", "jobs": [], "research_updates": {}}, ensure_ascii=False)
        event = {"type": "item.completed", "item": {"type": "agent_message", "text": answer}}
        record = eventlog.normalize_jsonl(
            json.dumps(event, ensure_ascii=False).encode(), source="codex", task="task",
            path=self.calls / "events.jsonl", seq=1,
        )
        self.assertEqual(record["body"], "可读的中文分析")
        original = json.loads(record["raw"])
        self.assertIn('"research_updates"', original["item"]["text"])

    def test_unknown_events_and_terminal_controls_remain_visible_and_safe(self):
        path = self.calls / "events.jsonl"
        record = eventlog.normalize_jsonl(
            b'{"type":"future.event","value":7}', source="codex", task="task", path=path, seq=3
        )
        self.assertEqual(record["type"], "future.event")
        self.assertIn("原始记录", record["body"])
        self.assertEqual(eventlog.sanitize_terminal("ok\n\t\x1b[31mred\x1b[0m"), "ok\n\tred")

    def test_completed_command_output_is_linked_to_started_command(self):
        adapter = eventlog.EventAdapter()
        path = self.calls / "events.jsonl"
        started = adapter.codex(
            json.dumps({"type": "item.started", "item": {"type": "command_execution", "id": "cmd-7", "command": "python train.py"}}).encode(),
            task="task", path=path, seq=0,
        )
        completed = adapter.codex(
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "id": "cmd-7", "exit_code": 2, "duration_seconds": 1.25, "stdout": "partial", "stderr": "failed", "aggregated_output": "failed"}}).encode(),
            task="task", path=path, seq=1,
        )
        self.assertIn("python train.py", started["body"])
        self.assertIn("python train.py", completed["body"])
        self.assertIn("exit=2", completed["body"])
        self.assertIn("stdout:\npartial", completed["body"])
        self.assertIn("stderr:\nfailed", completed["body"])
        self.assertIn("耗时=1.25s", completed["body"])

    def test_logs_distinguish_codex_scheduler_and_training_sources(self):
        (self.root / "scheduler.log").write_text("2026-01-01T00:00:00 round=1 phase=batch\n")
        job = self.root / "round-001" / "job-0"
        job.mkdir(parents=True)
        (job / "train.log").write_text("training output\n")
        (job / "train.stderr.log").write_text("warning from stderr\n")
        event = {"type": "item.completed", "item": {"type": "agent_message", "text": "分析结论"}}
        (self.calls / "events.jsonl").write_text(json.dumps(event, ensure_ascii=False) + "\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            agent.logs(self.root, False, color="never")
        rendered = output.getvalue()
        self.assertIn("| scheduler |", rendered)
        self.assertIn("| codex |", rendered)
        self.assertIn("| train |", rendered)
        self.assertIn("分析结论", rendered)
        self.assertIn("stderr: warning from stderr", rendered)


if __name__ == "__main__":
    unittest.main()
