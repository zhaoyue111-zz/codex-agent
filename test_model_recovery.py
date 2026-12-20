import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import lab
import paths


CAPABILITIES = {
    "version": "codex-stub",
    "exec_help": "--sandbox --model --json --output-last-message --skip-git-repo-check",
    "resume_help": "resume --model --json --output-last-message --skip-git-repo-check",
}


class ModelRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "run"
        self.root.mkdir()
        self.folder = self.root / "call-001"
        self.folder.mkdir()
        (self.folder / "prompt.txt").write_text("stub prompt\n")
        self.project = self.base / "project"
        self.project.mkdir()
        self.state_dir = self.base / "state"
        patcher = patch.object(paths, "STATE", self.state_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state = {"session": "session-fixture", "history": [], "repairs": 0,
                      "codex_capabilities": CAPABILITIES}
        self.config = {
            "project": str(self.project),
            "codex": "unused",
            "model": "stub-model",
            "model_seconds": 3,
            "quota_seconds": 18000,
            "codex_exit_grace_seconds": 0.2,
            "proxy": {"network_recovery": {
                "error_threshold": 3,
                "error_window_seconds": 10,
                "terminate_grace_seconds": 0.2,
            }},
        }

    def stub(self, mode, *, count=5, delay=0.15):
        binary = self.base / f"codex-{mode}"
        binary.write_text(
            f"#!{sys.executable}\n"
            "import json, os, signal, sys, time\n"
            f"mode={mode!r}; count={count}; delay={delay!r}\n"
            "args=sys.argv\n"
            "print(json.dumps({'type':'thread.started','thread_id':'session-fixture'}), flush=True)\n"
            "if mode == 'network':\n"
            "  for _ in range(count):\n"
            "    print(json.dumps({'type':'error','message':'WebSocket reconnecting after TLS handshake EOF'}), flush=True)\n"
            "    time.sleep(delay)\n"
            "  time.sleep(20)\n"
            "elif mode == 'stderr_network':\n"
            "  for _ in range(count):\n"
            "    print('WebSocket reconnecting after TLS handshake EOF', file=sys.stderr, flush=True)\n"
            "    time.sleep(delay)\n"
            "  time.sleep(20)\n"
            "elif mode == 'silence':\n"
            "  time.sleep(20)\n"
            "elif mode == 'normal':\n"
            "  time.sleep(delay)\n"
            "  out=args[args.index('--output-last-message')+1]\n"
            "  with open(out,'w') as stream: json.dump({'answer':'ok'},stream)\n"
            "  print(json.dumps({'type':'turn.completed'}), flush=True)\n"
            "elif mode == 'quota':\n"
            "  print(json.dumps({'type':'error','message':'usage limit reached; retry later'}), flush=True)\n"
            "  raise SystemExit(1)\n"
            "elif mode == 'schema':\n"
            "  print(json.dumps({'type':'error','message':'invalid_json_schema while reconnecting to WebSocket'}), flush=True)\n"
            "  raise SystemExit(1)\n"
            "elif mode == 'auth':\n"
            "  print(json.dumps({'type':'error','message':'unauthorized while reconnecting to WebSocket'}), flush=True)\n"
            "  raise SystemExit(1)\n"
            "elif mode == 'sigkill':\n"
            "  os.kill(os.getpid(), signal.SIGKILL)\n"
        )
        binary.chmod(0o700)
        self.config["codex"] = str(binary)
        return binary

    def call(self, mode, manager=None, *, seconds=3, count=5, delay=0.15):
        self.stub(mode, count=count, delay=delay)
        self.config["model_seconds"] = seconds
        return lab.model(self.folder, self.config, self.state, (), os.environ.copy(), manager)

    def test_explicit_transport_errors_end_call_and_recover_same_session(self):
        manager = Mock()
        manager.recover_network_fault.return_value = True
        result = self.call("network", manager, count=5)
        self.assertEqual(result["error"], "network")
        self.assertEqual(result["session"], "session-fixture")
        manager.recover_network_fault.assert_called_once()
        metadata = json.loads((self.folder / "call-metadata.json").read_text())
        self.assertEqual(metadata["termination"], "network_failure")
        self.assertEqual(metadata["classification"], "network")
        self.assertTrue(metadata["termination_evidence"])
        self.assertIn("resume", metadata["arguments"])
        self.assertIn("session-fixture", metadata["arguments"])

    def test_stderr_transport_errors_are_captured_and_trigger_recovery(self):
        manager = Mock()
        manager.recover_network_fault.return_value = False
        result = self.call("stderr_network", manager, count=4)
        self.assertEqual(result["error"], "network")
        self.assertIn("TLS handshake EOF", (self.folder / "stderr.log").read_text())
        manager.recover_network_fault.assert_called_once()

    def test_silence_does_not_kill_and_normal_long_work_can_finish(self):
        manager = Mock()
        result = self.call("normal", manager, seconds=2, delay=0.5)
        self.assertEqual(result["answer"], {"answer": "ok"})
        manager.recover_network_fault.assert_not_called()

    def test_silence_reaches_call_deadline_without_network_switch(self):
        manager = Mock()
        result = self.call("silence", manager, seconds=0.5)
        self.assertEqual(result["error"], "model_deadline")
        self.assertEqual(result["termination_cause"], "call_deadline")
        manager.recover_network_fault.assert_not_called()

    def test_user_stop_cancels_call_without_network_switch(self):
        manager = Mock()
        timer = threading.Timer(0.25, (self.root / "STOP").touch)
        timer.start()
        self.addCleanup(timer.cancel)
        result = self.call("silence", manager, seconds=3)
        timer.join(timeout=1)
        self.assertEqual(result["error"], "interrupted")
        self.assertEqual(result["termination_cause"], "user_stop")
        manager.recover_network_fault.assert_not_called()

    def test_quota_does_not_trigger_node_selection(self):
        manager = Mock()
        result = self.call("quota", manager)
        self.assertEqual(result["error"], "quota")
        manager.recover_network_fault.assert_not_called()

    def test_invalid_schema_does_not_trigger_node_selection(self):
        manager = Mock()
        result = self.call("schema", manager)
        self.assertEqual(result["error"], "configuration")
        manager.recover_network_fault.assert_not_called()

    def test_auth_error_does_not_trigger_node_selection(self):
        manager = Mock()
        result = self.call("auth", manager)
        self.assertEqual(result["error"], "auth")
        manager.recover_network_fault.assert_not_called()

    def test_external_sigkill_and_oom_require_separate_evidence(self):
        manager = Mock()
        with patch("lab._oom_kill_count", side_effect=[10, 10]):
            external = self.call("sigkill", manager)
        self.assertEqual(external["error"], "external_sigkill")
        with patch("lab._oom_kill_count", side_effect=[20, 21]):
            oom = self.call("sigkill", manager)
        self.assertEqual(oom["error"], "oom_killed")
        manager.recover_network_fault.assert_not_called()


if __name__ == "__main__":
    unittest.main()
