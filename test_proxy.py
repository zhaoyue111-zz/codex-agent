import json
import os
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import yaml

import lab
import test_lab
from proxy_manager import ProxyManager, ProxyError


class ProxyTest(unittest.TestCase):
    cli = test_lab.LabTest.cli
    state = test_lab.LabTest.state
    wait_for = test_lab.LabTest.wait_for

    def setUp(self):
        test_lab.LabTest.setUp(self)
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            port = str(server.getsockname()[1])
        self.config = (
            yaml.safe_load((lab.HERE / "config.yaml").read_text()) | self.config
        )
        proxy = self.config["proxy"]
        proxy.update(
            mode="managed",
            url="http://127.0.0.1:" + port,
            probe_url="http://127.0.0.1/check",
            attempts=2,
            backoff=0.05,
            startup_timeout=3,
        )
        for key in ("start", "stop", "status"):
            proxy[key] = [
                sys.executable,
                str(lab.HERE / "tests/proxy_stub.py"),
                key,
                str(self.base),
                port,
            ]
        (self.base / "proxy.url").write_text(proxy["url"])
        home = patch.dict(os.environ, HOME=str(self.base))
        home.start()
        self.addCleanup(home.stop)
        self.manager = ProxyManager(proxy)
        self.addCleanup(self.cleanup_proxy)

    def cleanup_proxy(self):
        if (self.base / "online").exists():
            self.manager.control("stop")

    def timeline(self):
        files = [self.base / "proxy.log", self.events]
        events = [
            line.split()
            for path in files
            if path.exists()
            for line in path.read_text().splitlines()
        ]
        return [name for name, stamp in sorted(events, key=lambda item: float(item[1]))]

    def test_training_repair_and_wake(self):
        self.cli("start")
        self.assertEqual(self.state()["reason"], "completion_incomplete")
        cycle = ["on", "probe", "model", "off"]
        timeline = self.timeline()
        self.assertCountEqual(timeline[4:6], ["start0", "start1"])
        self.assertEqual(
            timeline[:4] + timeline[6:],
            cycle + ["end1"] + cycle + ["start0", "end0"] + cycle,
        )

    def test_network_failure(self):
        (self.base / "bad").touch()
        self.config["max_retries"] = 0
        self.cli("start")
        self.assertEqual(self.state()["reason"], "network")
        self.assertEqual(self.timeline(), ["on", "probe", "probe", "off"])

    def test_quota_wait(self):
        (self.base / "fault").write_text("usage limit reached")
        process = self.cli("start", True)
        try:
            self.wait_for(
                lambda: (self.root / "state.json").exists()
                and self.state()["phase"] == "waiting"
            )
            self.assertTrue(self.state()["session"])
            time.sleep(0.25)
            self.assertEqual(self.timeline(), ["on", "probe", "model", "off"])
        finally:
            process.kill()
            process.wait()
        state = self.state()
        state["retry_at"] = time.time() + 0.1
        lab.write(self.root / "state.json", state)
        (self.base / "fault").write_text("unauthorized")
        self.cli("resume")
        self.assertEqual(self.timeline(), ["on", "probe", "model", "off"] * 2)

    def test_scheduler_sigterm_releases_codex_lease(self):
        (self.base / "fault").write_text("sleep")
        process = self.cli("start", True)
        try:
            self.wait_for(lambda: (self.base / "sleeping").exists())
            process.terminate()
            process.wait(timeout=12)
            diagnostic_paths = [self.manager.events, self.root / "scheduler.log",
                                self.root / "scheduler.stderr.log"]
            diagnostic_paths.extend(self.root.rglob("call-metadata.json"))
            diagnostic_paths.extend(self.root.rglob("done.json"))
            diagnostic_paths.extend(self.root.rglob("stderr.log"))
            diagnostic_paths.extend(self.root.rglob("worker.stderr.log"))
            diagnostic_paths.extend(self.manager.lease_directory.glob("*.json"))
            diagnostics = "\n".join(
                path.name + ":\n" + path.read_text(errors="replace")[-5000:]
                for path in diagnostic_paths if path.exists()
            )
            self.assertEqual(self.timeline(), ["on", "probe", "model", "off"], diagnostics)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def holder(self):
        source = """import json,sys,time,proxy_manager
with proxy_manager.ProxyManager(json.loads(sys.argv[1])).acquire():
    print('ready',flush=True)
    time.sleep(15)
"""
        process = subprocess.Popen(
            [sys.executable, "-c", source, json.dumps(self.config["proxy"])],
            cwd=lab.HERE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(process.stdout.readline().strip(), "ready")
        process.stdout.close()
        return process

    def test_shared_crash_recovery(self):
        process = self.holder()
        try:
            with self.manager.acquire():
                self.assertTrue(self.manager.owner.exists())
            self.assertEqual(self.timeline(), ["on", "probe", "probe"])
        finally:
            process.kill()
            process.wait()
        self.manager.recover()
        self.assertEqual(self.timeline(), ["on", "probe", "probe", "off"])

    def test_preserve_manual(self):
        self.config["proxy"]["mode"] = "shared"
        self.manager = ProxyManager(self.config["proxy"])
        self.manager.control("start")
        self.wait_for(lambda: (self.base / "online").exists())
        with self.manager.acquire():
            self.assertFalse(self.manager.owner.exists())
        self.assertTrue((self.base / "online").exists())

    def test_managed_adopts_manual_and_quits(self):
        self.manager.control("start")
        self.wait_for(lambda: (self.base / "online").exists())
        with self.manager.acquire():
            self.assertTrue(self.manager.owner.exists())
        self.assertFalse((self.base / "online").exists())

    def test_dedicated_refuses_unowned_listener(self):
        self.manager.control("start")
        self.wait_for(lambda: (self.base / "online").exists())
        config = self.config["proxy"] | {"mode": "dedicated"}
        with self.assertRaisesRegex(ProxyError, "unowned"):
            with ProxyManager(config).acquire():
                pass

    def test_dedicated_starts_quits_and_restarts(self):
        config = self.config["proxy"] | {"mode": "dedicated"}
        manager = ProxyManager(config)
        with manager.acquire():
            self.assertTrue((self.base / "online").exists())
        self.assertFalse((self.base / "online").exists())
        with manager.acquire():
            self.assertTrue((self.base / "online").exists())
        self.assertFalse((self.base / "online").exists())
        self.assertEqual(self.timeline().count("on"), 2)
        self.assertEqual(self.timeline().count("off"), 2)

    def test_unknown_control(self):
        config = self.config["proxy"] | dict(start=[], status=[], stop=[], builtin_control=False)
        with self.assertRaises(ProxyError), ProxyManager(config).acquire():
            self.fail("must not invoke CLI")

    def test_https_tunnel(self):
        self.config["proxy"]["probe_url"] = "https://example.invalid/ready"
        with patch("proxy_manager.http.client.HTTPSConnection") as client:
            connection = client.return_value
            connection.getresponse.return_value.status = 200
            self.manager.check()
            connection.set_tunnel.assert_called_once_with("example.invalid", 443)
            connection.request.assert_called_once_with(
                "HEAD", "/ready", headers={"Connection": "close"}
            )

    def test_replaced_listener_not_stopped(self):
        process = self.holder()
        process.kill()
        process.wait()
        self.manager.control("stop")
        self.manager.control("start")
        self.wait_for(lambda: (self.base / "online").exists())
        self.manager.recover()
        self.assertTrue((self.base / "online").exists())
        self.assertFalse(self.manager.owner.exists())

    def test_parallel_agents(self):
        (self.base / "fault").write_text("sleep")
        self.config["model_seconds"] = 4
        first = self.cli("start", True)
        self.wait_for(lambda: (self.base / "sleeping").exists())
        self.root = self.base / "other"
        self.events.rename(self.base / "first.events")
        (self.base / "fault").write_text("unauthorized")
        self.cli("start")
        self.assertEqual(self.state()["reason"], "auth")
        self.assertIsNone(first.poll())
        self.assertTrue((self.base / "online").exists())
        self.assertEqual(first.wait(timeout=8), 0)
        self.assertFalse((self.base / "online").exists())
        self.assertEqual(self.timeline(), ["on", "probe", "probe", "model", "off"])

    def test_missing_local_weights(self):
        self.config["offline"]["weights"] = ["no-local-weights"]
        self.config["max_rounds"] = 1
        self.cli("start")
        self.assertEqual(self.state()["history"][0][0]["error"], "checkpoint")
        self.assertNotIn("start0", self.timeline())
