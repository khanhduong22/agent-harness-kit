"""End-to-end and adversarial red-team security tests for the read-only ops MCP pipeline."""

from __future__ import annotations

import base64
import http.server
import importlib.util
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_CLI = ROOT / "gateway" / "dist" / "src" / "cli.js"
OPS_CLI = ROOT / "gateway" / "dist" / "src" / "ops" / "cli.js"
GATEKEEPER_PY = ROOT / "gateway" / "server-side" / "mcp-ro-gatekeeper.py"
DOCKER_HELPER_PY = ROOT / "gateway" / "server-side" / "mcp-ro-docker.py"
GUARD_HOOK_SH = ROOT / "scripts" / "hooks" / "guard-prod-ssh.sh"
KIDO_INFRA_SETUP_SH = ROOT.parent / "kido-infra" / "scripts" / "setup-mcp-readonly.sh"


def _load_py_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _b64url_json(obj: dict[str, Any]) -> str:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _frame_docker_logs(lines: list[str]) -> bytes:
    out = bytearray()
    for line in lines:
        payload = (line + "\n").encode("utf-8")
        out.extend(b"\x01\x00\x00\x00")
        out.extend(len(payload).to_bytes(4, "big"))
        out.extend(payload)
    return bytes(out)


class _UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _make_mock_docker_server(sock_path: Path, state: dict[str, Any]) -> _UnixThreadingHTTPServer:
    secret_db_pw = "super" + "secret"
    secret_jwt = "xyz_" + "jwt_value"
    secret_stripe = "sk_live_" + "51AbCdEfGhIjKlMnOpQrStUvWx"
    secret_bearer = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + "payload.signature123"
    pem_begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
    pem_end = "-----END " + "RSA PRIVATE KEY-----"

    containers = [
        {
            "Id": "abc1234567890fedcba",
            "Names": ["/index-api"],
            "Image": "ghcr.io/idx-vn/index-api:latest",
            "State": "running",
            "Status": "Up 3 hours (healthy)",
            "Ports": [{"IP": "127.0.0.1", "PrivatePort": 3005, "PublicPort": 3005, "Type": "tcp"}],
        },
        {
            "Id": "def9876543210abcdef",
            "Names": ["/caddy"],
            "Image": "caddy:2.8-alpine",
            "State": "running",
            "Status": "Up 2 days",
            "Ports": [{"PrivatePort": 443, "PublicPort": 443, "Type": "tcp"}],
        },
    ]

    inspect_payload = {
        "Id": "abc1234567890fedcba",
        "Name": "/index-api",
        "Created": "2026-11-25T01:00:00Z",
        "Path": "node",
        "RestartCount": 0,
        "SizeRw": 104857600,
        "SizeRootFs": 1073741824,
        "State": {"Status": "running", "Running": True, "Pid": 4242, "Error": ""},
        "Config": {
            "Image": "ghcr.io/idx-vn/index-api:latest",
            "Cmd": ["dist/main.js"],
            "Entrypoint": ["docker-entrypoint.sh"],
            "WorkingDir": "/app",
            "Tty": False,
            "ExposedPorts": {"3005/tcp": {}},
            "Labels": {
                "com.docker.compose.service": "index-api",
                "app.api_secret": "should-be-redacted",
            },
            "Env": [
                f"POSTGRES_PASSWORD={secret_db_pw}",
                f"JWT_SECRET={secret_jwt}",
                "NODE_ENV=production",
            ],
        },
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped"},
            "Memory": 1073741824,
            "NetworkMode": "index-net",
        },
        "Mounts": [
            {
                "Type": "bind",
                "Source": "/opt/index-api/uploads",
                "Destination": "/app/uploads",
                "Mode": "rw",
                "RW": True,
            }
        ],
        "NetworkSettings": {
            "Ports": {"3005/tcp": [{"HostIp": "127.0.0.1", "HostPort": "3005"}]},
            "Networks": {"index-net": {"IPAddress": "172.18.0.5", "Gateway": "172.18.0.1"}},
        },
    }

    log_lines = [
        "2026-11-25T03:00:00Z INFO server listening on :3005",
        "2026-11-25T03:00:01Z ERROR db connect failed: postgres://admin:s3cr3t@db:5432/prod",
        f"2026-11-25T03:00:02Z WARN STRIPE_SECRET_KEY={secret_stripe}",
        f"2026-11-25T03:00:03Z WARN Authorization: Bearer {secret_bearer}",
        f"2026-11-25T03:00:04Z WARN {pem_begin}",
        "2026-11-25T03:00:05Z WARN MIIEowIBAAKCAQEAtestbody",
        f"2026-11-25T03:00:06Z WARN {pem_end}",
    ]

    stats_payload = {
        "id": "abc1234567890fedcba",
        "name": "/index-api",
        "cpu_stats": {
            "cpu_usage": {"total_usage": 2_000_000_000},
            "system_cpu_usage": 10_000_000_000,
            "online_cpus": 2,
        },
        "precpu_stats": {
            "cpu_usage": {"total_usage": 1_000_000_000},
            "system_cpu_usage": 5_000_000_000,
        },
        "memory_stats": {
            "usage": 268435456,
            "limit": 1073741824,
            "stats": {"cache": 16777216},
        },
        "networks": {"eth0": {"rx_bytes": 4096, "tx_bytes": 8192}},
        "blkio_stats": {"io_service_bytes_recursive": [{"op": "read", "value": 1024}]},
        "pids_stats": {"current": 14},
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            state["requests"].append(self.path)
            path_only = self.path.split("?", 1)[0]
            if path_only == "/containers/json":
                self._send_json(200, containers)
                return
            if path_only in ("/containers/index-api/json", "/containers/abc123456789/json"):
                self._send_json(200, inspect_payload)
                return
            if path_only in ("/containers/caddy/json",):
                caddy_meta = dict(inspect_payload, Id="def9876543210abcdef", Name="/caddy")
                self._send_json(200, caddy_meta)
                return
            if path_only in ("/containers/index-api/stats", "/containers/abc123456789/stats"):
                self._send_json(200, stats_payload)
                return
            if path_only in ("/containers/index-api/logs", "/containers/caddy/logs"):
                framed = _frame_docker_logs(log_lines)
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.docker.raw-stream")
                self.send_header("Content-Length", str(len(framed)))
                self.end_headers()
                self.wfile.write(framed)
                return
            self._send_json(404, {"message": f"no such container: {path_only}"})

    return _UnixThreadingHTTPServer(str(sock_path), Handler)


class _McpStdioClient:
    """Minimal newline-delimited JSON-RPC client for MCP stdio servers."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self._next_id = 1

    def __enter__(self) -> "_McpStdioClient":
        init_res = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "redteam-verifier", "version": "1.0.0"},
            },
        )
        assert "result" in init_res, f"initialize failed: {init_res}"
        self.notify("notifications/initialized", {})
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass

    def notify(self, method: str, params: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        req_id = self._next_id
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

        while True:
            line = self.proc.stdout.readline()
            if not line:
                stderr = self.proc.stderr.read() if self.proc.stderr else ""
                raise AssertionError(f"MCP server closed stdout before responding to {method}. stderr={stderr!r}")
            line = line.strip()
            if not line:
                continue
            parsed = json.loads(line)
            if parsed.get("id") == req_id:
                return parsed


class OpsReadonlySecurityTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="ops-ro-sec-")
        cls.tmp_dir = Path(cls._tmp.name)

        cls.mock_root = cls.tmp_dir / "mock-linux-root"
        (cls.mock_root / "proc").mkdir(parents=True)
        (cls.mock_root / "opt" / "app").mkdir(parents=True)
        (cls.mock_root / "etc" / "caddy").mkdir(parents=True)
        (cls.mock_root / "etc" / "nginx").mkdir(parents=True)
        (cls.mock_root / "etc" / "systemd" / "system").mkdir(parents=True)
        (cls.mock_root / "etc" / "ssh").mkdir(parents=True)
        (cls.mock_root / "root" / ".ssh").mkdir(parents=True)
        (cls.mock_root / "www" / "wwwroot" / "site").mkdir(parents=True)
        (cls.mock_root / "var" / "log" / "nginx").mkdir(parents=True)
        (cls.mock_root / "var" / "log" / "caddy").mkdir(parents=True)

        (cls.mock_root / "proc" / "uptime").write_text("12345.67 23456.78\n", encoding="utf-8")
        (cls.mock_root / "proc" / "loadavg").write_text("0.42 0.35 0.28 1/256 4242\n", encoding="utf-8")
        (cls.mock_root / "proc" / "meminfo").write_text(
            "MemTotal:        8192000 kB\nMemFree:         2048000 kB\n",
            encoding="utf-8",
        )
        (cls.mock_root / "proc" / "sys" / "net" / "ipv4").mkdir(parents=True)
        (cls.mock_root / "proc" / "sys" / "net" / "core").mkdir(parents=True)
        (cls.mock_root / "proc" / "sys" / "net" / "ipv4" / "tcp_congestion_control").write_text(
            "cubic\n", encoding="utf-8"
        )
        (cls.mock_root / "proc" / "sys" / "net" / "ipv4" / "tcp_available_congestion_control").write_text(
            "reno cubic bbr\n", encoding="utf-8"
        )
        (cls.mock_root / "proc" / "sys" / "net" / "core" / "default_qdisc").write_text(
            "fq\n", encoding="utf-8"
        )
        (cls.mock_root / "proc" / "sys" / "net" / "core" / "somaxconn").write_text(
            "4096\n", encoding="utf-8"
        )
        (cls.mock_root / "proc" / "sys" / "net" / "ipv4" / "tcp_max_syn_backlog").write_text(
            "4096\n", encoding="utf-8"
        )

        secret_stripe = "sk_live_" + "51AbCdEfGhIjKlMnOpQrStUvWx"
        secret_bearer = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + "payload.signature123"
        pem_begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
        pem_end = "-----END " + "RSA PRIVATE KEY-----"

        (cls.mock_root / "opt" / "app" / "docker-compose.yml").write_text(
            "\n".join(
                [
                    "services:",
                    "  api:",
                    "    image: ghcr.io/idx-vn/index-api:latest",
                    "    ports:",
                    "      - '127.0.0.1:3005:3005'",
                    "    # postgres://admin:s3cr3t@db:5432/prod",
                    f"    # STRIPE_SECRET_KEY={secret_stripe}",
                    f"    # Authorization: Bearer {secret_bearer}",
                    f"    # {pem_begin} test {pem_end}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (cls.mock_root / "opt" / "app" / ".env").write_text(
            "TOP_SECRET_ENV=env_secret_value\n",
            encoding="utf-8",
        )
        (cls.mock_root / "opt" / "app" / ".env.production").write_text(
            "PROD_KEY=prod_secret_value\n",
            encoding="utf-8",
        )
        (cls.mock_root / "opt" / "app" / "secrets.json").write_text('{"api":"val"}\n', encoding="utf-8")
        (cls.mock_root / "opt" / "app" / "id_ed25519").write_text("PRIVATE KEY\n", encoding="utf-8")
        (cls.mock_root / "etc" / "caddy" / "Caddyfile").write_text(
            "api.example.com {\n  reverse_proxy 127.0.0.1:3005\n}\n",
            encoding="utf-8",
        )
        (cls.mock_root / "etc" / "caddy" / "cert.pem").write_text("CERT\n", encoding="utf-8")
        (cls.mock_root / "etc" / "nginx" / "origin.key").write_text("KEY\n", encoding="utf-8")
        (cls.mock_root / "etc" / "shadow").write_text("root:!:19000:0:99999:7:::\n", encoding="utf-8")
        (cls.mock_root / "root" / ".ssh" / "authorized_keys").write_text("ssh-ed25519 AAAA\n", encoding="utf-8")

        # Symlink escape fixtures inside mock root
        (cls.mock_root / "opt" / "app" / "compose-to-env.yml").symlink_to(
            cls.mock_root / "opt" / "app" / ".env"
        )
        (cls.mock_root / "opt" / "app" / "link-to-shadow").symlink_to(
            cls.mock_root / "etc" / "shadow"
        )
        (cls.mock_root / "opt" / "app" / "link-relative-escape").symlink_to("../../etc/shadow")

        # Proxy log fixtures
        (cls.mock_root / "var" / "log" / "nginx" / "access.log").write_text(
            '127.0.0.1 - - "GET /ok HTTP/1.1" 200 123\n'
            '127.0.0.1 - - "GET /missing HTTP/1.1" 404 45\n'
            '127.0.0.1 - - "GET /boom HTTP/1.1" 502 99\n',
            encoding="utf-8",
        )

        # Mock CLI tools (systemctl, journalctl, ss, free) so systemd_status & host_overview succeed cleanly
        cls.mock_bin = cls.tmp_dir / "bin"
        cls.mock_bin.mkdir(parents=True)
        for tool_name, output in {
            "systemctl": "● caddy.service - Caddy\n   Active: active (running)\n",
            "journalctl": "Nov 25 03:00:00 host caddy[100]: serving TLS\n",
            "ss": "Netid State Recv-Q Send-Q Local Address:Port Peer Address:Port\ntcp LISTEN 0 128 0.0.0.0:443 0.0.0.0:*\n",
            "free": "               total        used        free\nMem:           7.8Gi       2.1Gi       5.7Gi\n",
        }.items():
            script = cls.mock_bin / tool_name
            script.write_text(f"#!/bin/sh\nprintf '%s' {json.dumps(output)}\n", encoding="utf-8")
            script.chmod(0o755)

        # Start mock AF_UNIX Docker Engine server
        cls.docker_state: dict[str, Any] = {"requests": []}
        cls.docker_sock = cls.tmp_dir / "docker.sock"
        cls.docker_server = _make_mock_docker_server(cls.docker_sock, cls.docker_state)
        cls.docker_thread = threading.Thread(target=cls.docker_server.serve_forever, daemon=True)
        cls.docker_thread.start()

        # Local test identity key file (dummy file for list_hosts existence check)
        cls.identity_file = cls.tmp_dir / "id_ed25519_test"
        cls.identity_file.write_text("dummy-test-key\n", encoding="utf-8")
        cls.identity_file.chmod(0o600)

        cls.hosts_config = cls.tmp_dir / "ops-hosts.json"
        cls.hosts_config.write_text(
            json.dumps(
                {
                    "mock-prod": {
                        "fleet": "kido-infra",
                        "tier": "prod",
                        "hostname": "192.0.2.10",
                        "port": 2222,
                        "user": "mcp_ro",
                        "identityFile": str(cls.identity_file),
                        "description": "Mock test node",
                        "enabled": True,
                    },
                    "disabled-node": {
                        "fleet": "index",
                        "tier": "prod",
                        "hostname": "192.0.2.99",
                        "port": 22,
                        "user": "mcp_ro",
                        "identityFile": str(cls.identity_file),
                        "enabled": False,
                    },
                }
            ),
            encoding="utf-8",
        )

        # Mock SSH wrapper bridging ssh.ts -> mcp-ro-gatekeeper.py
        cls.ssh_capture = cls.tmp_dir / "ssh-invocations.jsonl"
        cls.mock_ssh = cls.tmp_dir / "mock-ssh.sh"
        cls.mock_ssh.write_text(
            "\n".join(
                [
                    "#!/usr/bin/env bash",
                    "set -euo pipefail",
                    f"CAPTURE_FILE={json.dumps(str(cls.ssh_capture))}",
                    'python3 -c \'import json, sys; print(json.dumps(sys.argv[1:]))\' "$@" >> "$CAPTURE_FILE"',
                    'while [ $# -gt 0 ]; do',
                    '  if [ "$1" = "--" ]; then',
                    '    shift',
                    '    break',
                    '  fi',
                    '  shift',
                    'done',
                    'if [ $# -lt 2 ]; then',
                    '  echo "mock-ssh: expected <host> <action> [payload]" >&2',
                    '  exit 255',
                    'fi',
                    'HOST_ARG="$1"',
                    'ACTION_ARG="$2"',
                    'PAYLOAD_ARG="${3:-}"',
                    'unset SSH_CONNECTION',
                    'if [ -n "$PAYLOAD_ARG" ]; then',
                    '  export SSH_ORIGINAL_COMMAND="$ACTION_ARG $PAYLOAD_ARG"',
                    'else',
                    '  export SSH_ORIGINAL_COMMAND="$ACTION_ARG"',
                    'fi',
                    f'exec python3 {json.dumps(str(GATEKEEPER_PY))}',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        cls.mock_ssh.chmod(0o755)

        cls.gateway_config = cls.tmp_dir / "gateway.config.json"
        cls.gateway_config.write_text(
            json.dumps(
                {
                    "mount": {
                        "ops": {
                            "command": "node",
                            "args": [str(OPS_CLI)],
                            "env": {
                                "OPS_HOSTS_CONFIG": str(cls.hosts_config),
                                "OPS_SSH_BIN": str(cls.mock_ssh),
                                "MCP_RO_TEST_MODE": "1",
                                "MCP_RO_ROOT_PREFIX": str(cls.mock_root),
                                "MCP_RO_DOCKER_HELPER": str(DOCKER_HELPER_PY),
                                "MCP_RO_DOCKER_SOCK": str(cls.docker_sock),
                            },
                        }
                    },
                    "export": [
                        "ops:list_hosts",
                        "ops:host_overview",
                        "ops:docker_ps",
                        "ops:docker_stats",
                        "ops:docker_logs",
                        "ops:docker_inspect",
                        "ops:systemd_status",
                        "ops:proxy_logs",
                        "ops:read_config",
                    ],
                    "env": {"local": {}},
                    "defaultEnvironment": "local",
                }
            ),
            encoding="utf-8",
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.docker_server.shutdown()
        cls.docker_server.server_close()
        cls._tmp.cleanup()

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["PATH"] = f"{self.mock_bin}:{env.get('PATH', '')}"
        env["OPS_HOSTS_CONFIG"] = str(self.hosts_config)
        env["OPS_SSH_BIN"] = str(self.mock_ssh)
        env["MCP_RO_TEST_MODE"] = "1"
        env["MCP_RO_ROOT_PREFIX"] = str(self.mock_root)
        env["MCP_RO_DOCKER_HELPER"] = str(DOCKER_HELPER_PY)
        env["MCP_RO_DOCKER_SOCK"] = str(self.docker_sock)
        if extra:
            env.update(extra)
        return env

    def _run_gatekeeper(
        self,
        raw_ssh_cmd: str,
        *,
        extra_env: dict[str, str] | None = None,
        unset_keys: tuple[str, ...] = ("SSH_CONNECTION",),
    ) -> subprocess.CompletedProcess[str]:
        env = self._base_env(extra_env)
        for key in unset_keys:
            env.pop(key, None)
        env["SSH_ORIGINAL_COMMAND"] = raw_ssh_cmd
        return subprocess.run(
            [sys.executable, str(GATEKEEPER_PY)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def _run_hook(self, payload: dict[str, Any], hosts_config: Path | None = None) -> dict[str, Any]:
        env = dict(os.environ)
        env["OPS_HOSTS_CONFIG"] = str(hosts_config or self.hosts_config)
        proc = subprocess.run(
            [str(GUARD_HOOK_SH)],
            input=json.dumps(payload),
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, f"hook failed: {proc.stderr}")
        return json.loads(proc.stdout.strip())

    def test_01_full_pipeline_e2e_all_9_tools_via_gateway_cli(self) -> None:
        env = self._base_env()
        env.pop("SSH_CONNECTION", None)
        with _McpStdioClient(
            ["node", str(GATEWAY_CLI), "serve", "--config", str(self.gateway_config)],
            env=env,
        ) as client:
            tools_resp = client.request("tools/list", {})
            tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
            expected_tools = [
                "ops__list_hosts",
                "ops__host_overview",
                "ops__docker_ps",
                "ops__docker_stats",
                "ops__docker_logs",
                "ops__docker_inspect",
                "ops__systemd_status",
                "ops__proxy_logs",
                "ops__read_config",
            ]
            for name in expected_tools:
                self.assertIn(name, tool_names)

            def call_tool(name: str, arguments: dict[str, Any]) -> str:
                resp = client.request("tools/call", {"name": name, "arguments": arguments})
                result = resp["result"]
                self.assertFalse(result.get("isError", False), f"{name} returned error: {result}")
                return "\n".join(b.get("text", "") for b in result.get("content", []))

            # 1. list_hosts
            hosts_out = json.loads(call_tool("ops__list_hosts", {}))
            host_ids = {h["host"]: h for h in hosts_out["hosts"]}
            self.assertTrue(host_ids["mock-prod"]["enabled"])
            self.assertTrue(host_ids["mock-prod"]["identityFileExists"])
            self.assertFalse(host_ids["disabled-node"]["enabled"])

            # 2. host_overview
            overview_out = call_tool("ops__host_overview", {"host": "mock-prod"})
            self.assertIn("=== UPTIME ===", overview_out)
            self.assertIn("12345.67", overview_out)
            self.assertIn("=== KERNEL NETWORK (sysctl) ===", overview_out)
            self.assertIn("net.ipv4.tcp_congestion_control = cubic", overview_out)
            self.assertIn("net.core.default_qdisc = fq", overview_out)
            self.assertIn("net.core.somaxconn = 4096", overview_out)

            # 3. docker_ps
            ps_out = call_tool("ops__docker_ps", {"host": "mock-prod", "all": True})
            self.assertIn("index-api", ps_out)
            self.assertIn("caddy", ps_out)

            # 4. docker_stats
            stats_out = call_tool("ops__docker_stats", {"host": "mock-prod", "container": "index-api"})
            self.assertIn("index-api", stats_out)
            self.assertIn("MiB", stats_out)

            # 5. docker_logs (must scrub secrets!)
            logs_out = call_tool("ops__docker_logs", {"host": "mock-prod", "container": "index-api", "lines": 50})
            self.assertIn("server listening on :3005", logs_out)
            self.assertNotIn("s3cr3t", logs_out)
            self.assertNotIn("51AbCdEfGhIjKlMnOpQrStUvWx", logs_out)
            self.assertNotIn("payload.signature123", logs_out)
            self.assertNotIn("MIIEowIBAAKCAQEAtestbody", logs_out)
            self.assertIn("[REDACTED", logs_out)

            # 6. docker_inspect (must strip Config.Env values and preserve EnvKeysOnly)
            inspect_out = call_tool("ops__docker_inspect", {"host": "mock-prod", "container": "index-api"})
            inspect_json = json.loads(inspect_out)[0]
            self.assertEqual(
                inspect_json["Config"]["EnvKeysOnly"],
                ["JWT_SECRET", "NODE_ENV", "POSTGRES_PASSWORD"],
            )
            self.assertNotIn("Env", inspect_json["Config"])
            self.assertNotIn("super" + "secret", inspect_out)
            self.assertNotIn("xyz_" + "jwt_value", inspect_out)
            self.assertEqual(inspect_json["SizeRw"], 104857600)
            self.assertEqual(inspect_json["SizeRootFs"], 1073741824)

            # 7. systemd_status
            systemd_out = call_tool("ops__systemd_status", {"host": "mock-prod", "unit": "caddy.service", "lines": 20})
            self.assertIn("SYSTEMCTL STATUS (caddy.service)", systemd_out)
            self.assertIn("serving TLS", systemd_out)

            # 8. proxy_logs
            proxy_out = call_tool(
                "ops__proxy_logs",
                {"host": "mock-prod", "proxy": "nginx", "stream": "access", "status_filter": "5xx"},
            )
            self.assertIn("502", proxy_out)
            self.assertNotIn("200", proxy_out)

            # 9. read_config (read + tree, and scrubbing in compose file)
            cfg_out = call_tool("ops__read_config", {"host": "mock-prod", "path": "/opt/app/docker-compose.yml"})
            self.assertIn("ghcr.io/idx-vn/index-api:latest", cfg_out)
            self.assertNotIn("s3cr3t", cfg_out)
            self.assertNotIn("51AbCdEfGhIjKlMnOpQrStUvWx", cfg_out)
            self.assertNotIn("payload.signature123", cfg_out)
            self.assertNotIn("PRIVATE KEY-----", cfg_out)

            tree_out = call_tool("ops__read_config", {"host": "mock-prod", "path": "/opt/app", "mode": "tree"})
            self.assertIn("docker-compose.yml", tree_out)
            self.assertIn(".env [REDACTED_SECRET_FILE]", tree_out)
            self.assertIn("compose-to-env.yml [REDACTED_SECRET_FILE]", tree_out)
            self.assertIn("link-to-shadow [REDACTED_SECRET_FILE]", tree_out)

            # Verify hardened SSH options and `--` placement before hostTarget
            captured = [
                json.loads(line)
                for line in self.ssh_capture.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertGreaterEqual(len(captured), 8)
            sample_argv = captured[0]
            self.assertIn("BatchMode=yes", sample_argv)
            self.assertIn("ForwardAgent=no", sample_argv)
            self.assertIn("ClearAllForwardings=yes", sample_argv)
            self.assertIn("PermitLocalCommand=no", sample_argv)
            dash_idx = sample_argv.index("--")
            self.assertEqual(sample_argv[dash_idx + 1], "192.0.2.10")

    def test_02_redteam_ssh_original_command_injection_vectors(self) -> None:
        injection_vectors = [
            "rm -rf /",
            "host_overview; whoami",
            "host_overview $(id)",
            "host_overview `id`",
            "host_overview | cat /etc/passwd",
            "host_overview > /tmp/pwn",
            "host_overview && uname -a",
            "bash",
            "/bin/sh -c id",
            "scp -t /tmp",
            "nc -e /bin/sh 127.0.0.1 4444",
            "host_overview\nwhoami",
            "host_overview\ne30",
            "host_overview\rwhoami",
            "host_overview\tid",
            "host_overview\n",
            "unknown_action e30",
        ]
        for raw_cmd in injection_vectors:
            with self.subTest(raw_cmd=raw_cmd):
                proc = self._run_gatekeeper(raw_cmd)
                self.assertEqual(proc.returncode, 126, f"expected 126 for {raw_cmd!r}, got {proc.returncode}")
                self.assertEqual(proc.stdout, "")
                self.assertIn("DENIED", proc.stderr)

    def test_03_redteam_malicious_container_and_unit_names(self) -> None:
        bad_containers = ["--privileged", "nginx;id", "../shadow", "app$(id)", "-rf", "a b"]
        for bad in bad_containers:
            with self.subTest(container=bad):
                for action in ("docker_logs", "docker_inspect", "docker_stats"):
                    proc = self._run_gatekeeper(f"{action} {_b64url_json({'container': bad})}")
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(proc.stdout, "")
                    self.assertIn("DENIED", proc.stderr)

        bad_units = ["--privileged", "nginx;id", "../shadow", "-n", "caddy$(id)"]
        for bad in bad_units:
            with self.subTest(unit=bad):
                proc = self._run_gatekeeper(f"systemd_status {_b64url_json({'unit': bad})}")
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")
                self.assertIn("DENIED", proc.stderr)

    def test_04_redteam_symlink_escapes_and_direct_secret_paths(self) -> None:
        blocked_paths = [
            "/opt/app/compose-to-env.yml",
            "/opt/app/link-to-shadow",
            "/opt/app/link-relative-escape",
            "/opt/app/.env",
            "/opt/app/.env.production",
            "/etc/nginx/origin.key",
            "/etc/caddy/cert.pem",
            "/opt/app/id_ed25519",
            "/opt/app/secrets.json",
            "/root/.ssh/authorized_keys",
            "/opt/app/../../etc/shadow",
            "/etc/passwd",
            "/opt/app/.git/config",
            "/www/wwwroot/site/prod.sqlite",
        ]
        for target in blocked_paths:
            with self.subTest(path=target):
                proc = self._run_gatekeeper(f"read_config {_b64url_json({'path': target, 'mode': 'read'})}")
                self.assertNotEqual(proc.returncode, 0, f"expected denial for {target}")
                self.assertEqual(proc.stdout, "")
                self.assertIn("DENIED", proc.stderr)

                # Also verify client-side MCP server blocks non-symlink secret/traversal paths without SSH
                if "link" not in target and "compose-to-env" not in target:
                    env = self._base_env()
                    env.pop("SSH_CONNECTION", None)
                    with _McpStdioClient(["node", str(OPS_CLI)], env=env) as ops_client:
                        resp = ops_client.request(
                            "tools/call",
                            {"name": "read_config", "arguments": {"host": "mock-prod", "path": target}},
                        )
                        self.assertTrue(resp["result"].get("isError", False), f"ops server allowed {target}")

    def test_05_redteam_docker_inspect_and_scrubber_unit_vectors(self) -> None:
        gatekeeper = _load_py_module("mcp_ro_gatekeeper_mod", GATEKEEPER_PY)
        docker_helper = _load_py_module("mcp_ro_docker_mod", DOCKER_HELPER_PY)

        raw_inspect = {
            "Id": "1234",
            "Name": "/db",
            "Config": {
                "Image": "postgres:18",
                "Env": ["POSTGRES_PASSWORD=" + "supersecret", "JWT_SECRET=" + "xyz"],
                "Labels": {"secret_token": "tok"},
            },
            "HostConfig": {},
            "Mounts": [],
            "NetworkSettings": {"Networks": {}},
        }
        sanitized = docker_helper._sanitize_inspect_item(raw_inspect)
        dumped = json.dumps(sanitized)
        self.assertEqual(sanitized["Config"]["EnvKeysOnly"], ["JWT_SECRET", "POSTGRES_PASSWORD"])
        self.assertNotIn("supersecret", dumped)
        self.assertNotIn("xyz", dumped)

        pem_block = (
            "-----BEGIN " + "EC PRIVATE KEY-----\n"
            "MHcCAQEEIPayloadSecretBody\n"
            "-----END " + "EC PRIVATE KEY-----"
        )
        stripe_val = "sk_live_" + "9876543210abcdefghijklmnop"
        bearer_val = "eyJhbGciOiJIUzI1NiJ9." + "abc.def"
        dirty = (
            "dsn=postgres://admin:s3cr3t@db:5432/prod\n"
            f"STRIPE_SECRET_KEY={stripe_val}\n"
            f"Authorization: Bearer {bearer_val}\n"
            f"{pem_block}\n"
        )
        for scrub_fn in (gatekeeper.scrub_secrets, docker_helper.scrub_secrets):
            cleaned = scrub_fn(dirty)
            self.assertNotIn("s3cr3t", cleaned)
            self.assertNotIn(stripe_val, cleaned)
            self.assertNotIn(bearer_val, cleaned)
            self.assertNotIn("MHcCAQEEIPayloadSecretBody", cleaned)

        # Verify cgroup v2 (inactive_file) & cgroup v1 (total_inactive_file / cache) memory calculation
        v2_used, v2_limit, v2_pct = docker_helper._calc_memory_usage(
            {
                "usage": 8 * 1024 * 1024 * 1024,
                "limit": 8 * 1024 * 1024 * 1024,
                "stats": {"inactive_file": 6 * 1024 * 1024 * 1024},
            }
        )
        self.assertEqual(v2_used, 2 * 1024 * 1024 * 1024)
        self.assertEqual(v2_limit, 8 * 1024 * 1024 * 1024)
        self.assertAlmostEqual(v2_pct, 25.0)

        v1_used, _, v1_pct = docker_helper._calc_memory_usage(
            {
                "usage": 512 * 1024 * 1024,
                "limit": 1024 * 1024 * 1024,
                "stats": {"total_inactive_file": 128 * 1024 * 1024, "cache": 64 * 1024 * 1024},
            }
        )
        self.assertEqual(v1_used, 384 * 1024 * 1024)
        self.assertAlmostEqual(v1_pct, 37.5)

        # Verify read_config distinguishes ACL PermissionError (126) from FileNotFoundError (1)
        if os.geteuid() != 0:
            locked_dir = self.mock_root / "www" / "wwwroot" / "site" / "locked-acl"
            locked_dir.mkdir(parents=True, exist_ok=True)
            locked_file = locked_dir / "vhost.conf"
            locked_file.write_text("server {}\n", encoding="utf-8")
            try:
                locked_dir.chmod(0o000)
                proc_read = self._run_gatekeeper(
                    f"read_config {_b64url_json({'path': '/www/wwwroot/site/locked-acl/vhost.conf', 'mode': 'read'})}"
                )
                self.assertEqual(proc_read.returncode, 126)
                self.assertIn("permission denied", proc_read.stderr.lower())

                proc_tree = self._run_gatekeeper(
                    f"read_config {_b64url_json({'path': '/www/wwwroot/site/locked-acl', 'mode': 'tree'})}"
                )
                self.assertEqual(proc_tree.returncode, 126)
                self.assertIn("permission denied", proc_tree.stderr.lower())
            finally:
                locked_dir.chmod(0o755)
                locked_file.unlink(missing_ok=True)
                locked_dir.rmdir()

    def test_06_test_mode_ignored_whenever_ssh_connection_is_set(self) -> None:
        canary_dir = self.mock_root / "opt" / "canary-ssh-conn"
        canary_dir.mkdir(parents=True, exist_ok=True)
        (canary_dir / "app.yml").write_text("canary: true\n", encoding="utf-8")

        # When SSH_CONNECTION is set, MCP_RO_TEST_MODE=1 MUST be ignored (no test root prefix, no test socket).
        proc = self._run_gatekeeper(
            f"read_config {_b64url_json({'path': '/opt/canary-ssh-conn/app.yml', 'mode': 'read'})}",
            extra_env={"SSH_CONNECTION": "198.51.100.1 54321 192.0.2.10 22"},
            unset_keys=(),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("canary: true", proc.stdout)

        before_reqs = len(self.docker_state["requests"])
        docker_env = self._base_env({"SSH_CONNECTION": "198.51.100.1 54321 192.0.2.10 22"})
        subprocess.run(
            [sys.executable, str(DOCKER_HELPER_PY), "ps", _b64url_json({"all": True})],
            env=docker_env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(
            len(self.docker_state["requests"]),
            before_reqs,
            "mcp-ro-docker must not use MCP_RO_DOCKER_SOCK when SSH_CONNECTION is set",
        )

    def test_07_guard_prod_ssh_hook_denies_and_allows(self) -> None:
        deny_cmds = [
            "ssh contabo 'docker ps'",
            "ssh root@144.91.88.242 uptime",
            "scp x ovh:/tmp",
            "rsync -avz . linkpul-vps:/opt",
            "bash -c 'ssh contabo id'",
            "echo ok && ssh mock-prod uptime",
            "ssh -J index-dev-data contabo",
            "ssh -J index-dev-signoz contabo",
        ]
        for cmd in deny_cmds:
            with self.subTest(deny_cmd=cmd):
                res = self._run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}})
                self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "deny")

        allow_cmds = [
            "git push origin main",
            "git fetch --all",
            "ssh -T git@github.com",
            "ssh index-dev-api 'docker ps'",
            "rsync -avz . index-dev-api:/opt",
            "ssh index-dev-data 'docker ps'",
            "ssh root@38.127.216.51 uptime",
            "rsync -avz . index-dev-data:/opt",
            "scp x 38.127.216.51:/tmp",
            "ssh index-dev-signoz 'docker ps'",
            "ssh root@195.114.193.157 uptime",
            "rsync -avz . index-dev-signoz:/opt",
            "scp x 195.114.193.157:/tmp",
            "bun test",
        ]
        for cmd in allow_cmds:
            with self.subTest(allow_cmd=cmd):
                res = self._run_hook({"tool_name": "Bash", "tool_input": {"command": cmd}})
                self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], "allow")

        dynamic_hosts_cfg = self.tmp_dir / "ops-hosts-dev-data.json"
        dynamic_hosts_cfg.write_text(
            json.dumps(
                {
                    "mock-prod": {
                        "fleet": "kido-infra",
                        "tier": "prod",
                        "hostname": "192.0.2.10",
                        "port": 2222,
                        "user": "mcp_ro",
                        "identityFile": str(self.identity_file),
                        "enabled": True,
                    },
                    "index-dev-data": {
                        "fleet": "index",
                        "tier": "dev",
                        "hostname": "38.127.216.51",
                        "port": 2222,
                        "user": "mcp_ro",
                        "identityFile": str(self.identity_file),
                        "enabled": True,
                    },
                    "index-dev-signoz": {
                        "fleet": "index",
                        "tier": "dev",
                        "hostname": "195.114.193.157",
                        "port": 2222,
                        "user": "mcp_ro",
                        "identityFile": str(self.identity_file),
                        "enabled": True,
                    },
                }
            ),
            encoding="utf-8",
        )
        for cmd, expected in [
            ("ssh index-dev-data 'docker ps'", "allow"),
            ("ssh root@38.127.216.51 uptime", "allow"),
            ("rsync -avz . index-dev-data:/opt", "allow"),
            ("ssh index-dev-signoz 'docker ps'", "allow"),
            ("ssh root@195.114.193.157 uptime", "allow"),
            ("rsync -avz . index-dev-signoz:/opt", "allow"),
            ("ssh mock-prod uptime", "deny"),
        ]:
            with self.subTest(dynamic_cmd=cmd, expected=expected):
                res = self._run_hook(
                    {"tool_name": "Bash", "tool_input": {"command": cmd}},
                    hosts_config=dynamic_hosts_cfg,
                )
                self.assertEqual(res["hookSpecificOutput"]["permissionDecision"], expected)

    def test_08_shell_syntax_checks(self) -> None:
        scripts = [
            ROOT / "gateway" / "server-side" / "setup-mcp-readonly.sh",
            ROOT / "gateway" / "server-side" / "provision-remote.sh",
            GUARD_HOOK_SH,
        ]
        if KIDO_INFRA_SETUP_SH.is_file():
            scripts.append(KIDO_INFRA_SETUP_SH)

        for script in scripts:
            with self.subTest(script=str(script)):
                proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, timeout=10)
                self.assertEqual(proc.returncode, 0, f"bash -n failed on {script}: {proc.stderr}")

    def test_09_docker_argv_secret_scrubbing(self) -> None:
        mod = _load_py_module("mcp_ro_docker_argv", DOCKER_HELPER_PY)

        self.assertEqual(
            mod.scrub_argv(["redis-server", "--requirepass", "s3cr3t-redis"]),
            ["redis-server", "--requirepass", "[REDACTED]"],
        )

        inline_out = mod.scrub_argv(["--password=" + "topsecret", "sh", "-c", "redis-cli -a inlinepw ping"])
        joined = " ".join(inline_out)
        self.assertNotIn("topsecret", joined)
        self.assertNotIn("inlinepw", joined)
        self.assertIn("[REDACTED]", joined)

        sanitized = mod._sanitize_inspect_item(
            {
                "Id": "1234567890",
                "Name": "/redis",
                "Created": "2026-12-06T00:00:00Z",
                "Path": "/bin/sh?TOKEN=" + "pathsecret99",
                "SizeRw": 1024,
                "SizeRootFs": 2048,
                "Config": {
                    "Image": "redis:7",
                    "Cmd": ["redis-server", "--requirepass", "cmdsecret88"],
                    "Entrypoint": "sh -c 'app --api-key=entrysecret77'",
                },
            }
        )
        serialized = json.dumps(sanitized)
        for leak in ("pathsecret99", "cmdsecret88", "entrysecret77"):
            self.assertNotIn(leak, serialized)
        self.assertEqual(sanitized["SizeRw"], 1024)
        self.assertEqual(sanitized["SizeRootFs"], 2048)
        self.assertEqual(sanitized["Config"]["Cmd"], ["redis-server", "--requirepass", "[REDACTED]"])


if __name__ == "__main__":
    unittest.main()
