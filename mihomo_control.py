"""Loopback-only Mihomo controller discovery and route inspection.

FlClash owns the generated core configuration.  This module reads its actual
external-controller value when available and never edits a subscription or
guesses a controller port.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import errno
import json
import os
from pathlib import Path
import re
import socket
import stat
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import paths


GROUP_TYPES = {"selector", "urltest", "fallback", "loadbalance", "relay"}
MUTABLE_GROUP_TYPES = {"selector"}
REGION_NAME = re.compile(
    r"(?:日本|新加坡|japan|singapore|🇯🇵|🇸🇬|(?<![A-Za-z])JP(?![A-Za-z])|(?<![A-Za-z])SG(?![A-Za-z]))",
    re.IGNORECASE,
)
NON_NODE_NAME = re.compile(
    r"(?:DIRECT|REJECT|PASS|COMPATIBLE|剩余流量|套餐(?:到期|信息)?|到期时间|"
    r"remaining\s*(?:traffic|data)|traffic\s*(?:remaining|reset)|subscription\s*(?:expires|info))",
    re.IGNORECASE,
)
OPENAI_DOMAINS = (
    "api.openai.com",
    "chatgpt.com",
    "auth.openai.com",
    "openai.com",
    "oaiusercontent.com",
    "oaistatic.com",
)


class ControllerError(RuntimeError):
    pass


@dataclass(frozen=True)
class ControllerConfig:
    url: str
    secret: str
    source: str
    secret_file: Path


def flclash_config_path() -> Path:
    explicit = os.environ.get("FLCLASH_CONFIG_FILE")
    if explicit:
        return Path(explicit).expanduser().resolve()
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    return (data_home / "com.follow.clash" / "config.yaml").resolve()


def _loopback_controller_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ControllerError("FlClash external controller is disabled")
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ControllerError("controller address is malformed") from exc
    if parsed.scheme != "http" or not parsed.hostname or port is None:
        raise ControllerError("controller must be an explicit local HTTP address with a port")
    try:
        loopback = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ControllerError("controller address is not a numeric loopback address")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ControllerError("controller URL must not contain credentials, query or fragment")
    if parsed.path not in ("", "/"):
        raise ControllerError("controller URL must not include a path")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return f"http://{host}:{port}"


def _secure_secret_file(directory: Path, name: str) -> Path:
    requested = Path(name)
    if requested.is_absolute() or ".." in requested.parts:
        raise ControllerError("controller secret_file must stay inside the private config directory")
    parent = directory.resolve()
    target = (parent / requested).resolve()
    if not target.is_relative_to(parent):
        raise ControllerError("controller secret_file escapes the private config directory")
    return target


def _store_secret(path: Path, secret: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_mode & 0o077:
        raise ControllerError("private config directory must not be group/world accessible")
    if path.is_file() and path.read_text().strip() == secret:
        os.chmod(path, 0o600)
        return
    fd, temporary = tempfile.mkstemp(prefix=".proxy-secret-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(secret + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def resolve_controller(proxy_config: dict[str, Any] | None = None, *, persist_secret=True,
                       app_config_path: Path | None = None, config_dir: Path | None = None):
    """Return ``(ControllerConfig | None, reason)`` without exposing secrets.

    An explicit controller URL requires a private secret file.  Otherwise the
    exact endpoint and secret are read from FlClash's generated local config.
    """
    options = (proxy_config or {}).get("controller", {}) or {}
    if not isinstance(options, dict):
        return None, "invalid controller configuration"
    private_dir = Path(config_dir or paths.CONFIG).expanduser().resolve()
    secret_name = options.get("secret_file", "proxy-controller.secret")
    try:
        secret_path = _secure_secret_file(private_dir, str(secret_name))
    except (OSError, ControllerError) as exc:
        return None, str(exc)

    explicit_url = options.get("url")
    source = "Codex private config"
    secret = ""
    if explicit_url:
        try:
            url = _loopback_controller_url(explicit_url)
            secret = secret_path.read_text(encoding="utf-8").strip()
        except (OSError, ControllerError) as exc:
            return None, f"explicit controller unavailable: {exc}"
    else:
        if options.get("auto_discover", True) is False:
            return None, "controller auto-discovery disabled"
        app_path = Path(app_config_path or flclash_config_path())
        if not app_path.is_file():
            return None, f"FlClash config not found: {app_path}"
        try:
            import yaml
            app = yaml.safe_load(app_path.read_text(encoding="utf-8")) or {}
        except Exception as exc:
            return None, f"cannot read FlClash config: {type(exc).__name__}"
        if not isinstance(app, dict):
            return None, "FlClash config root is not a mapping"
        external = app.get("external-controller")
        if not external:
            return None, f"external controller disabled in {app_path}"
        try:
            url = _loopback_controller_url(external)
        except ControllerError as exc:
            return None, f"unsafe FlClash controller setting: {exc}"
        secret = str(app.get("secret") or "").strip()
        source = str(app_path)

    if not secret:
        return None, f"controller secret is not configured (source: {source})"
    if persist_secret and source != "Codex private config":
        try:
            _store_secret(secret_path, secret)
        except OSError as exc:
            return None, f"cannot store controller secret in private config: {type(exc).__name__}"
        except ControllerError as exc:
            return None, str(exc)
    elif source == "Codex private config" and persist_secret:
        try:
            mode = stat.S_IMODE(secret_path.stat().st_mode)
            if mode & 0o077:
                os.chmod(secret_path, 0o600)
        except OSError as exc:
            return None, f"cannot secure controller secret file: {type(exc).__name__}"
    return ControllerConfig(url, secret, source, secret_path), "ready"


class MihomoController:
    def __init__(self, config: ControllerConfig, timeout=4.0):
        self.config = config
        self.timeout = float(timeout)
        # Controller traffic must stay on loopback even when Codex or the shell
        # has a global proxy configured. Keep this opener local to this client.
        self.opener = build_opener(ProxyHandler({}))

    def request(self, method: str, path: str, payload=None, timeout=None):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {"Authorization": "Bearer " + self.config.secret}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.config.url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout if timeout is None else timeout) as response:
                body = response.read()
        except HTTPError as exc:
            raise ControllerError(f"controller HTTP {exc.code} for {method} {path.split('?')[0]}") from exc
        except (OSError, URLError, TimeoutError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            category = _transport_error_category(reason)
            cause_type = type(reason).__name__
            wrapper = "URLError: " if isinstance(exc, URLError) else ""
            raise ControllerError(
                f"controller {method} {path.split('?')[0]} failed: {category} ({wrapper}{cause_type})"
            ) from exc
        if not body:
            return None
        try:
            return json.loads(body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ControllerError(f"controller returned invalid JSON for {path.split('?')[0]}") from exc

    def proxies(self):
        value = self.request("GET", "/proxies") or {}
        result = value.get("proxies", value) if isinstance(value, dict) else None
        if not isinstance(result, dict):
            raise ControllerError("controller /proxies response is invalid")
        return result

    def rules(self):
        value = self.request("GET", "/rules") or {}
        result = value.get("rules", value) if isinstance(value, dict) else None
        if not isinstance(result, list):
            raise ControllerError("controller /rules response is invalid")
        return result

    def connections(self):
        value = self.request("GET", "/connections") or {}
        result = value.get("connections", []) if isinstance(value, dict) else None
        if not isinstance(result, list):
            raise ControllerError("controller /connections response is invalid")
        return result

    def delay(self, node: str, probe_url: str, timeout_ms: int) -> int:
        query = urlencode({"url": probe_url, "timeout": int(timeout_ms), "expected": "200-399/401/405"})
        value = self.request("GET", f"/proxies/{quote(node, safe='')}/delay?{query}", timeout=max(0.1, timeout_ms / 1000 + 0.5))
        delay = value.get("delay") if isinstance(value, dict) else None
        if type(delay) is not int or delay <= 0 or delay > 65535:
            raise ControllerError("delay result is invalid")
        return delay

    def select(self, group: str, member: str):
        self.request("PUT", f"/proxies/{quote(group, safe='')}", {"name": member})


def _transport_error_category(reason):
    """Expose useful socket failure classes without copying unsafe error text."""
    if isinstance(reason, (TimeoutError,)):
        return "timeout"
    if isinstance(reason, socket.gaierror):
        return "dns"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(reason, ConnectionResetError):
        return "connection_reset"
    if isinstance(reason, OSError):
        return {
            errno.ECONNREFUSED: "connection_refused",
            errno.ETIMEDOUT: "timeout",
            errno.EHOSTUNREACH: "host_unreachable",
            errno.ENETUNREACH: "network_unreachable",
            errno.ECONNRESET: "connection_reset",
            errno.EPIPE: "connection_broken_pipe",
        }.get(reason.errno, "os_error")
    if isinstance(reason, str) and ("timed out" in reason.casefold() or "timeout" in reason.casefold()):
        return "timeout"
    return "transport_error"


def _is_group(proxy: Any) -> bool:
    return isinstance(proxy, dict) and str(proxy.get("type", "")).casefold() in GROUP_TYPES


def _host_matches_domain(host: str, domain: str) -> bool:
    host, domain = host.rstrip(".").casefold(), domain.rstrip(".").casefold()
    return host == domain or host.endswith("." + domain)


def _rule_matches(rule: dict[str, Any], host: str) -> bool:
    if (rule.get("extra") or {}).get("disabled"):
        return False
    kind = str(rule.get("type", "")).upper()
    payload = str(rule.get("payload", "")).strip().casefold()
    if kind == "DOMAIN":
        return host.casefold() == payload
    if kind == "DOMAIN-SUFFIX":
        return _host_matches_domain(host, payload)
    if kind == "DOMAIN-KEYWORD":
        return payload in host.casefold()
    if kind == "DOMAIN-REGEX":
        try:
            return bool(re.search(payload, host, re.IGNORECASE))
        except re.error:
            return False
    return False


def _connection_host(connection: dict[str, Any]) -> str:
    metadata = connection.get("metadata") or {}
    for key in ("host", "destinationHost", "destination_host", "remoteDestination"):
        value = metadata.get(key)
        if isinstance(value, str) and value:
            return value.split(":", 1)[0].strip("[]")
    host = metadata.get("host")
    return host if isinstance(host, str) else ""


def find_openai_route_roots(proxies: dict[str, Any], rules: list[dict[str, Any]],
                            connections: list[dict[str, Any]] | None = None,
                            domains=OPENAI_DOMAINS):
    """Return route groups proven by live chains or ordered domain rules."""
    roots: list[str] = []
    evidence: list[str] = []
    for connection in connections or []:
        host = _connection_host(connection)
        payload = str(connection.get("rulePayload", ""))
        domain_hit = any(_host_matches_domain(host, domain) for domain in domains)
        payload_hit = any(domain in payload.casefold() for domain in domains)
        if not (domain_hit or payload_hit):
            continue
        chain = connection.get("chains") or connection.get("providerChains") or []
        for item in chain:
            if item in proxies and _is_group(proxies[item]):
                if item not in roots:
                    roots.append(item)
                evidence.append(f"connection:{host or payload}:{item}")
                break
    if roots:
        return roots, evidence

    for host in domains:
        for rule in rules:
            kind = str(rule.get("type", "")).upper()
            matched = _rule_matches(rule, host)
            if kind in ("MATCH", "FINAL"):
                matched = True
            if not matched:
                continue
            target = rule.get("proxy")
            if isinstance(target, str) and target in proxies and _is_group(proxies[target]):
                if target not in roots:
                    roots.append(target)
                evidence.append(f"rule:{host}:{kind}:{rule.get('payload', '')}:{target}")
            break
    return roots, evidence


def _regional_node(name: str, proxy: Any) -> bool:
    if not isinstance(name, str) or not REGION_NAME.search(name) or _is_group(proxy):
        return False
    if NON_NODE_NAME.search(name):
        return False
    if not isinstance(proxy, dict):
        return False
    kind = str(proxy.get("type", "")).casefold()
    if kind in {"direct", "reject", "pass", "compatible", "selector", "urltest", "fallback", "loadbalance", "relay"}:
        return False
    if proxy.get("all"):
        return False
    return True


def route_candidates(proxies: dict[str, Any], roots: list[str]):
    """Expand only mutable selector groups and return leaf-node paths."""
    result: list[dict[str, Any]] = []

    def walk(group_name, steps, visiting):
        group = proxies.get(group_name)
        if not _is_group(group) or str(group.get("type", "")).casefold() not in MUTABLE_GROUP_TYPES:
            return
        if group_name in visiting:
            return
        choices = group.get("all", [])
        if not isinstance(choices, list):
            return
        next_visiting = visiting | {group_name}
        for member in choices:
            if not isinstance(member, str):
                continue
            path = steps + [(group_name, member)]
            child = proxies.get(member)
            if _is_group(child):
                walk(member, path, next_visiting)
            elif _regional_node(member, child):
                result.append({"node": member, "path": path})

    for root in roots:
        walk(root, [], set())
    unique = {}
    for item in result:
        key = (item["node"], tuple(tuple(step) for step in item["path"]))
        unique[key] = item
    return list(unique.values())


def current_route(proxies: dict[str, Any], roots: list[str]):
    routes = []
    for root in roots:
        path = []
        current = root
        seen = set()
        while current in proxies and _is_group(proxies[current]) and current not in seen:
            seen.add(current)
            selected = proxies[current].get("now")
            path.append({"group": current, "selected": selected})
            if not isinstance(selected, str):
                break
            current = selected
        routes.append({"root": root, "path": path, "node": current if current not in seen else None})
    return routes

