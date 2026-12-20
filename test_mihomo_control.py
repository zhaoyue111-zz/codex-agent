import json
import os
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import mihomo_control
import paths
from proxy_manager import NetworkError, ProxyManager, _proc_identity


def sample_proxies():
    return {
        "ChatGPT": {"name": "ChatGPT", "type": "Selector", "all": ["节点选择"], "now": "节点选择"},
        "节点选择": {"name": "节点选择", "type": "Selector",
                  "all": ["日本JP-HY2", "新加坡SG-A", "日本 DIRECT",
                          "套餐到期：长期有效", "REJECT", "DIRECT"],
                  "now": "日本JP-HY2"},
        "日本JP-HY2": {"name": "日本JP-HY2", "type": "Hysteria2"},
        "新加坡SG-A": {"name": "新加坡SG-A", "type": "AnyTLS"},
        "日本 DIRECT": {"name": "日本 DIRECT", "type": "Direct"},
        "套餐到期：长期有效": {"name": "套餐到期：长期有效", "type": "Direct"},
        "REJECT": {"name": "REJECT", "type": "Reject"},
        "DIRECT": {"name": "DIRECT", "type": "Direct"},
        "自动选择": {"name": "自动选择", "type": "URLTest", "all": ["日本JP-HY2"]},
    }


class ControllerStub:
    def __init__(self, delay_values=None, delay_fail=()):
        self.proxies_data = sample_proxies()
        self.rules_data = [{"type": "DOMAIN-SUFFIX", "payload": "openai.com", "proxy": "ChatGPT"},
                           {"type": "MATCH", "payload": "", "proxy": "GLOBAL"}]
        self.connections_data = []
        self.delay_values = delay_values or {"日本JP-HY2": 12, "新加坡SG-A": 22}
        self.delay_fail = set(delay_fail)
        self.delay_calls = []
        self.select_calls = []

    def proxies(self):
        return self.proxies_data

    def rules(self):
        return self.rules_data

    def connections(self):
        return self.connections_data

    def delay(self, node, probe_url, timeout_ms):
        self.delay_calls.append((node, probe_url, timeout_ms))
        if node in self.delay_fail:
            raise mihomo_control.ControllerError("stub delay failed")
        return self.delay_values.get(node)

    def select(self, group, member):
        self.select_calls.append((group, member))
        self.proxies_data[group]["now"] = member


class HttpStub:
    class Response:
        def __init__(self, value=None):
            self.body = b"" if value is None else json.dumps(value).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return self.body

    def __init__(self, delay_sleep=0):
        self.proxies_data = sample_proxies()
        self.delay_sleep = delay_sleep
        self.delay_paths = []
        self.auth = []
        self.url = "http://127.0.0.1:58321"
        self.patcher = patch("mihomo_control.urlopen", self.urlopen)
        self.patcher.start()

    def urlopen(self, request, timeout=None):
        self.auth.append(request.get_header("Authorization"))
        parsed = urlsplit(request.full_url)
        if parsed.path.endswith("/delay"):
            self.delay_paths.append(parsed.path)
            if self.delay_sleep:
                raise TimeoutError("simulated controller delay timeout")
            return self.Response({"delay": 17})
        if parsed.path == "/proxies" and request.method == "GET":
            return self.Response({"proxies": self.proxies_data})
        if parsed.path == "/rules" and request.method == "GET":
            return self.Response({"rules": [{"type": "DOMAIN-SUFFIX", "payload": "openai.com", "proxy": "ChatGPT"}]})
        if parsed.path == "/connections" and request.method == "GET":
            return self.Response({"connections": []})
        if request.method == "PUT" and parsed.path.startswith("/proxies/"):
            group = unquote(parsed.path.removeprefix("/proxies/"))
            member = json.loads(request.data)["name"]
            self.proxies_data[group]["now"] = member
            return self.Response()
        raise mihomo_control.ControllerError("unexpected stub request")

    def close(self):
        self.patcher.stop()


class MihomoControlTests(unittest.TestCase):
    def test_chatgpt_rules_and_nested_selectors_expand_to_real_nodes(self):
        proxies = sample_proxies()
        roots, evidence = mihomo_control.find_openai_route_roots(
            proxies,
            [
                {"type": "DOMAIN", "payload": "example.com", "proxy": "节点选择"},
                {"type": "DOMAIN-SUFFIX", "payload": "openai.com", "proxy": "ChatGPT"},
                {"type": "MATCH", "payload": "", "proxy": "GLOBAL"},
            ],
        )
        self.assertEqual(roots, ["ChatGPT"])
        self.assertIn("rule:api.openai.com:DOMAIN-SUFFIX:openai.com:ChatGPT", evidence)
        candidates = mihomo_control.route_candidates(proxies, roots)
        self.assertEqual({item["node"] for item in candidates}, {"日本JP-HY2", "新加坡SG-A"})
        self.assertTrue(all(item["path"][0] == ("ChatGPT", "节点选择") for item in candidates))

    def test_live_connection_chain_takes_precedence_over_rules(self):
        proxies = sample_proxies()
        roots, evidence = mihomo_control.find_openai_route_roots(
            proxies,
            [{"type": "MATCH", "proxy": "GLOBAL", "payload": ""}],
            [{"metadata": {"host": "api.openai.com"}, "chains": ["ChatGPT", "日本JP-HY2"],
              "rulePayload": "openai.com"}],
        )
        self.assertEqual(roots, ["ChatGPT"])
        self.assertTrue(evidence[0].startswith("connection:api.openai.com"))

    def test_name_aliases_and_non_nodes(self):
        proxies = {
            "🇯🇵 Tokyo": {"type": "Vmess"},
            "SG-Edge": {"type": "Trojan"},
            "Singapore 02": {"type": "HTTP"},
            "套餐到期：长期有效": {"type": "Direct"},
            "日本-组": {"type": "Selector", "all": ["🇯🇵 Tokyo"]},
            "REJECT": {"type": "Reject"},
        }
        self.assertTrue(mihomo_control._regional_node("🇯🇵 Tokyo", proxies["🇯🇵 Tokyo"]))
        self.assertTrue(mihomo_control._regional_node("SG-Edge", proxies["SG-Edge"]))
        self.assertTrue(mihomo_control._regional_node("Singapore 02", proxies["Singapore 02"]))
        self.assertFalse(mihomo_control._regional_node("套餐到期：长期有效", proxies["套餐到期：长期有效"]))
        self.assertFalse(mihomo_control._regional_node("日本-组", proxies["日本-组"]))

    def test_controller_discovery_uses_actual_loopback_and_stores_secret_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            app = base / "flclash.yaml"
            app.write_text("external-controller: 127.0.0.1:59321\nsecret: actual-local-secret\n")
            config_dir = base / "private"
            config_dir.mkdir(mode=0o700)
            endpoint, detail = mihomo_control.resolve_controller(
                {}, app_config_path=app, config_dir=config_dir
            )
            self.assertEqual(detail, "ready")
            self.assertEqual(endpoint.url, "http://127.0.0.1:59321")
            self.assertEqual(endpoint.secret_file.read_text().strip(), "actual-local-secret")
            self.assertEqual(endpoint.secret_file.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("actual-local-secret", detail)

    def test_controller_disabled_and_non_loopback_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            app = base / "flclash.yaml"
            app.write_text("external-controller: ''\nsecret: ''\n")
            endpoint, detail = mihomo_control.resolve_controller(
                {}, app_config_path=app, config_dir=base / "private"
            )
            self.assertIsNone(endpoint)
            self.assertIn("disabled", detail)
            app.write_text("external-controller: 0.0.0.0:9090\nsecret: not-printed\n")
            endpoint, detail = mihomo_control.resolve_controller(
                {}, app_config_path=app, config_dir=base / "private"
            )
            self.assertIsNone(endpoint)
            self.assertIn("not a numeric loopback", detail)
            self.assertNotIn("not-printed", detail)
            app.write_text("external-controller: 127.0.0.1:not-a-port\nsecret: hidden\n")
            endpoint, detail = mihomo_control.resolve_controller(
                {}, app_config_path=app, config_dir=base / "private"
            )
            self.assertIsNone(endpoint)
            self.assertIn("malformed", detail)

    def test_http_controller_refreshes_encoded_node_delay_and_puts_selection(self):
        stub = HttpStub()
        self.addCleanup(stub.close)
        endpoint = mihomo_control.ControllerConfig(stub.url, "stub-secret", "test", Path("/tmp/unused"))
        controller = mihomo_control.MihomoController(endpoint)
        self.assertEqual(controller.delay("日本JP-HY2", "https://chatgpt.com/", 1000), 17)
        controller.select("ChatGPT", "新加坡SG-A")
        self.assertIn("%E6%97%A5%E6%9C%ACJP-HY2", stub.delay_paths[0])
        self.assertEqual(stub.proxies_data["ChatGPT"]["now"], "新加坡SG-A")
        self.assertTrue(all(value == "Bearer stub-secret" for value in stub.auth))

    def test_controller_delay_timeout_is_excluded(self):
        stub = HttpStub(delay_sleep=0.25)
        self.addCleanup(stub.close)
        endpoint = mihomo_control.ControllerConfig(stub.url, "stub-secret", "test", Path("/tmp/unused"))
        controller = mihomo_control.MihomoController(endpoint, timeout=0.05)
        with self.assertRaises(mihomo_control.ControllerError):
            controller.delay("日本JP-HY2", "https://chatgpt.com/", 100)

    def test_candidate_delay_timeout_is_logged_and_excluded(self):
        stub = HttpStub(delay_sleep=0.25)
        self.addCleanup(stub.close)
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config_dir = base / "private"
            config_dir.mkdir(mode=0o700)
            (config_dir / "proxy-secret").write_text("stub-secret")
            with patch.object(paths, "STATE", base / "state"), patch.object(paths, "CONFIG", config_dir):
                proxy = {"enabled": True, "mode": "shared", "url": "http://127.0.0.1:19004",
                         "probe_url": "https://chatgpt.com/", "attempts": 1, "backoff": 0.01,
                         "retry_seconds": 1, "retry_cap": 2, "startup_timeout": 1, "probe_timeout": 1,
                         "controller": {"url": stub.url, "secret_file": "proxy-secret",
                                        "delay_total_timeout_seconds": 2}}
                manager = ProxyManager(proxy)
                self.assertFalse(manager.select_best_node("candidate_delay_timeout"))
                events = [json.loads(line) for line in manager.events.read_text().splitlines()]
                candidate_events = [item for item in events if item["action"] == "node_candidate_test"]
                self.assertEqual(len(candidate_events), 2)
                self.assertTrue(all(item["outcome"] == "failed" for item in candidate_events))

    def test_slowest_failure_falls_through_to_next_target_verified_node(self):
        stub = HttpStub()
        self.addCleanup(stub.close)
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            state = base / "state"
            config_dir = base / "private"
            config_dir.mkdir(mode=0o700)
            (config_dir / "proxy-secret").write_text("stub-secret")
            patches = [
                patch.object(paths, "STATE", state),
                patch.object(paths, "CONFIG", config_dir),
                patch("mail_notice.kick"),
            ]
            for item in patches:
                item.start()
                self.addCleanup(item.stop)
            proxy = {
                "enabled": True,
                "mode": "managed",
                "url": "http://127.0.0.1:19001",
                "probe_url": "https://chatgpt.com/",
                "attempts": 1,
                "backoff": 0.01,
                "retry_seconds": 1,
                "retry_cap": 2,
                "startup_timeout": 1,
                "probe_timeout": 1,
                "controller": {"url": stub.url, "secret_file": "proxy-secret", "delay_concurrency": 2},
            }
            manager = ProxyManager(proxy)
            manager.check = lambda **_kwargs: (
                (_ for _ in ()).throw(NetworkError("node target failed"))
                if stub.proxies_data["节点选择"]["now"] == "日本JP-HY2" else None
            )
            stub.proxies_data["节点选择"]["now"] = "日本JP-HY2"
            self.assertTrue(manager.select_best_node("test_target_fallback"))
            self.assertEqual(stub.proxies_data["节点选择"]["now"], "新加坡SG-A")
            self.assertEqual(len(stub.delay_paths), 2)

    def test_all_candidates_invalid_and_control_unavailable_are_bounded_failures(self):
        stub = HttpStub()
        self.addCleanup(stub.close)
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config_dir = base / "private"
            config_dir.mkdir(mode=0o700)
            (config_dir / "proxy-secret").write_text("stub-secret")
            with patch.object(paths, "STATE", base / "state"), patch.object(paths, "CONFIG", config_dir):
                proxy = {"enabled": True, "mode": "shared", "url": "http://127.0.0.1:19002",
                         "probe_url": "https://chatgpt.com/", "attempts": 1, "backoff": 0.01,
                         "retry_seconds": 1, "retry_cap": 2, "startup_timeout": 1, "probe_timeout": 1,
                         "controller": {"url": stub.url, "secret_file": "proxy-secret"}}
                manager = ProxyManager(proxy)
                from mihomo_control import MihomoController
                original = MihomoController.delay
                MihomoController.delay = lambda *_args, **_kwargs: 0
                self.addCleanup(setattr, MihomoController, "delay", original)
                self.assertFalse(manager.select_best_node("invalid_delays"))
                manager.lease_directory.mkdir(parents=True, exist_ok=True)
                (manager.lease_directory / "other-agent.json").write_text(json.dumps({
                    "process": _proc_identity(os.getpid()), "lease": "other-agent.json"
                }))
                self.assertFalse(manager.select_best_node("coordinated_active_call"))
                self.assertEqual(stub.delay_paths, [])

    def test_unavailable_controller_does_not_switch_or_wait_unboundedly(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config_dir = base / "private"
            config_dir.mkdir(mode=0o700)
            (config_dir / "proxy-secret").write_text("stub-secret")
            with patch.object(paths, "STATE", base / "state"), patch.object(paths, "CONFIG", config_dir):
                proxy = {"enabled": True, "mode": "shared", "url": "http://127.0.0.1:19003",
                         "probe_url": "https://chatgpt.com/", "attempts": 1, "backoff": 0.01,
                         "retry_seconds": 1, "retry_cap": 2, "startup_timeout": 1, "probe_timeout": 1,
                         "controller": {"url": "http://127.0.0.1:1", "secret_file": "proxy-secret",
                                        "selection_probe_timeout_seconds": 1}}
                manager = ProxyManager(proxy)
                with patch("mihomo_control.urlopen", side_effect=TimeoutError("stub unavailable")):
                    self.assertFalse(manager.select_best_node("controller_unavailable"))
                events = [json.loads(line) for line in manager.events.read_text().splitlines()]
                self.assertEqual(events[-1]["action"], "node_selection")
                self.assertEqual(events[-1]["outcome"], "controller_query_failed")


if __name__ == "__main__":
    unittest.main()
