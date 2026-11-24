"""Tests for account pool store, quota prober, web/proxy gateway, and pool MCP tools."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "plugins" / "agy-usage" / "server"
sys.path.insert(0, str(SERVER_DIR))

from accounts import (  # noqa: E402
    build_account_commands,
    delete_account,
    get_secret,
    load_pool,
    mask_secret,
    pin_account,
    save_pool,
    set_pool_prefs,
    upsert_account,
)
from main import UsageMcpServer, _assemble_ui_html  # noqa: E402
from quotas import (  # noqa: E402
    format_countdown,
    load_live_antigravity_quotas,
    probe_account_quota,
    refresh_pool_quotas,
    save_live_antigravity_quotas,
    validate_base_url,
)
from web_gateway import create_web_server  # noqa: E402


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    server: "_MockUpstreamServer"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _reply(self, code: int, obj: dict, headers: dict | None = None) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/usage/token/":
            if self.headers.get("Authorization") == "Bearer sk-legacy-404":
                return self._reply(404, {"error": "not found"})
            return self._reply(200, {"data": {"total_granted": 100.0, "total_used": 25.0, "total_available": 75.0}})
        if self.path == "/v1/dashboard/billing/subscription":
            return self._reply(200, {"hard_limit_usd": 50.0})
        if self.path.startswith("/v1/dashboard/billing/usage"):
            return self._reply(200, {"total_usage": 1000.0})
        if self.path == "/api/v1/key":
            return self._reply(200, {"data": {"limit": 20.0, "usage": 5.0, "limit_remaining": 15.0}})
        if self.path == "/v1beta/models":
            if not self.headers.get("x-goog-api-key"):
                return self._reply(401, {"error": "missing goog header"})
            return self._reply(200, {"models": [{"name": "models/gemini-2.5-pro", "displayName": "Gemini 2.5 Pro"}]})
        if self.path == "/v1/models":
            if self.headers.get("Authorization") == "Bearer sk-rate-429":
                return self._reply(429, {"error": "rate limit"})
            if self.headers.get("x-api-key"):
                return self._reply(200, {"data": [{"id": "claude-sonnet-4-6"}]}, {"anthropic-ratelimit-requests-remaining": "42"})
            return self._reply(200, {"data": [{"id": "gpt-5.6"}]})
        self._reply(404, {"error": "unknown"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        _ = self.rfile.read(length) if length > 0 else b""
        if self.server.mode == "429":
            return self._reply(429, {"error": "quota exceeded"})
        return self._reply(200, {"ok": True, "upstream": self.server.label, "auth": self.headers.get("Authorization", "")})


class _MockUpstreamServer(ThreadingHTTPServer):
    def __init__(self, label: str, mode: str = "ok") -> None:
        self.label, self.mode = label, mode
        super().__init__(("127.0.0.1", 0), _MockUpstreamHandler)


def _http_call(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}, exc.read()


class AgyUsagePoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._prev_kc = os.environ.get("AGY_DISABLE_KEYCHAIN")
        os.environ["AGY_DISABLE_KEYCHAIN"] = "1"

    def tearDown(self) -> None:
        if self._prev_kc is None:
            os.environ.pop("AGY_DISABLE_KEYCHAIN", None)
        else:
            os.environ["AGY_DISABLE_KEYCHAIN"] = self._prev_kc

    def test_accounts_seeding_crud_masking_and_active_env_perms(self) -> None:
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("short"), "****")
        self.assertEqual(mask_secret("sk-1234567890abcdef"), "sk-12...cdef")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "home", root / "data"
            (home / ".claude").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)

            pool = load_pool(data_dir, home_dir=home)
            ids = [a["id"] for a in pool["accounts"]]
            self.assertEqual(ids, ["agy-default", "agy-claude-pool", "claude-cli-main", "codex-cli-main"])
            self.assertEqual(pool["pinned_account_id"], "agy-default")

            raw_secret = "sk-ant-supersecret-9876543210"
            pool = upsert_account(
                data_dir,
                {"name": "Claude Proxy Work", "provider": "claude", "kind": "newapi_proxy", "tier": "PAYG",
                 "surface": "Proxy", "priority": 2, "base_url": "https://proxy.example.com", "api_key": raw_secret},
                home_dir=home,
            )
            acc = next(a for a in pool["accounts"] if a["id"] == "claude-proxy-work")
            self.assertTrue(acc["has_secret"])
            self.assertEqual(acc["masked_key"], mask_secret(raw_secret))
            self.assertNotIn("api_key", acc)
            self.assertEqual(get_secret(data_dir, "claude-proxy-work"), raw_secret)
            self.assertNotIn(raw_secret, (data_dir / "accounts.json").read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE((data_dir / "secrets.json").stat().st_mode), 0o600)

            cli_pool = upsert_account(data_dir, {"name": "Work Claude CLI", "provider": "claude", "kind": "cli_profile"}, home_dir=home)
            cli_acc = next(a for a in cli_pool["accounts"] if a["id"] == "work-claude-cli")
            self.assertEqual(cli_acc["profile_dir"], "~/.agent-accounts/claude/work-claude-cli")
            self.assertTrue((home / ".agent-accounts" / "claude" / "work-claude-cli").is_dir())
            cmds = build_account_commands(cli_acc)
            self.assertIn("CLAUDE_CONFIG_DIR=", cmds["login_cmd"])

            pinned = pin_account(data_dir, "claude-proxy-work", routing_mode="priority_failover", home_dir=home)
            self.assertEqual((pinned["routing_mode"], pinned["pinned_account_id"]), ("priority_failover", "claude-proxy-work"))
            env_file = home / ".agent-accounts" / "active.env"
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            env_txt = env_file.read_text(encoding="utf-8")
            self.assertIn("export AGY_ACTIVE_ACCOUNT=claude-proxy-work", env_txt)
            self.assertIn("ANTHROPIC_BASE_URL=https://proxy.example.com", env_txt)
            self.assertIn(raw_secret, env_txt)

            prefs = set_pool_prefs(data_dir, ui_lang="en")
            self.assertEqual(prefs["ui_lang"], "en")
            after_del = delete_account(data_dir, "claude-proxy-work")
            self.assertEqual(after_del["pinned_account_id"], "")
            self.assertEqual(get_secret(data_dir, "claude-proxy-work"), "")

    def test_quotas_probes_ssrf_and_live_quotas(self) -> None:
        for bad in ("http://example.com", "http://169.254.169.254/latest", "file:///etc/passwd", "http://10.0.0.5", "https://user:pw@example.com"):
            with self.assertRaises(ValueError):
                validate_base_url(bad)
        self.assertEqual(validate_base_url("https://proxy.example.com/"), "https://proxy.example.com")
        self.assertEqual(validate_base_url("http://127.0.0.1:8080/"), "http://127.0.0.1:8080")
        self.assertEqual(format_countdown("2026-11-24T04:59:00Z", now_ts=1795478400.0)[1], "4h 59m")

        srv = _MockUpstreamServer("probe")
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                home, data_dir = root / "h", root / "d"
                (home / ".claude").mkdir(parents=True)
                (home / ".claude" / ".credentials.json").write_text("{}", encoding="utf-8")

                future_3h = datetime.fromtimestamp(time.time() + 10800, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                save_live_antigravity_quotas(data_dir, {
                    "models": ["gemini-4-carbon-high", "claude-sonnet-4-6", "gpt-oss-120b-medium"],
                    "display_names": {"gemini-4-carbon-high": "Gemini 4 Carbon", "claude-sonnet-4-6": "Claude Sonnet 4.6"},
                    "quotas": {
                        "gemini-4-carbon-high": {"quota_remaining": "95%", "quota_resets": future_3h},
                        "claude-sonnet-4-6": {"quota_remaining": "41%", "quota_resets": "2099-01-01T00:00:00Z"},
                    },
                })
                self.assertEqual(load_live_antigravity_quotas(data_dir)["quotas"]["claude-sonnet-4-6"]["quota_remaining"], "41%")

                snap = {"quota": {"weekly_pct": 12.0, "sprint_5h_pct": 5.0, "sprint_5h_spent_usd": 1.2, "weekly_spent_usd": 6.0},
                        "daily_series": [{"cost_usd": 2.5}], "by_harness": {"claude": {"cost_usd": 4.0}}}

                q_gem = probe_account_quota({"id": "agy-default", "provider": "gemini", "kind": "antigravity_live"}, "", data_dir=data_dir, usage_snap=snap)
                self.assertEqual((q_gem["mode"], q_gem["pct_5h_remaining"]), ("window_rings", 95.0))
                q_cla = probe_account_quota({"id": "agy-claude-pool", "provider": "claude", "kind": "antigravity_live"}, "", data_dir=data_dir, usage_snap=snap)
                self.assertEqual((q_cla["mode"], q_cla["pct_week_remaining"], q_cla["pct_5h_remaining"]), ("window_rings", 41.0, 100.0))

                q_na = probe_account_quota({"id": "na1", "provider": "claude", "kind": "newapi_proxy", "base_url": base}, "sk-ok", data_dir=data_dir)
                self.assertEqual((q_na["mode"], q_na["balance_pct_remaining"]), ("balance_bar", 75.0))
                q_na404 = probe_account_quota({"id": "na2", "provider": "claude", "kind": "newapi_proxy", "base_url": base}, "sk-legacy-404", data_dir=data_dir)
                self.assertEqual(q_na404["balance_pct_remaining"], 80.0)

                q_or = probe_account_quota({"id": "or1", "provider": "openai", "kind": "openrouter", "base_url": base}, "sk-or", data_dir=data_dir)
                self.assertEqual((q_or["mode"], q_or["balance_pct_remaining"]), ("balance_bar", 75.0))

                q_dg = probe_account_quota({"id": "dg", "provider": "gemini", "kind": "direct_api", "base_url": base}, "key-g", data_dir=data_dir, usage_snap=snap)
                self.assertEqual((q_dg["mode"], q_dg["models_count"]), ("spend_caps", 1))
                q_dc = probe_account_quota({"id": "dc", "provider": "claude", "kind": "direct_api", "base_url": base}, "key-c", data_dir=data_dir, usage_snap=snap)
                self.assertIn("42 reqs", q_dc["message"])
                q_429 = probe_account_quota({"id": "do", "provider": "openai", "kind": "direct_api", "base_url": base}, "sk-rate-429", data_dir=data_dir)
                self.assertEqual(q_429["status"], "cooldown")

                pool = load_pool(data_dir, home_dir=home)
                refreshed = refresh_pool_quotas(data_dir, pool, get_secret, usage_snap=snap, home_dir=home)
                self.assertEqual(refreshed["pool_summary"]["total_accounts"], 3)
                self.assertEqual(refreshed["pool_summary"]["ready_count"], 3)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_web_gateway_rpc_csrf_and_proxy_sticky_failover(self) -> None:
        up_a = _MockUpstreamServer("a", mode="429")
        up_b = _MockUpstreamServer("b", mode="ok")
        threading.Thread(target=up_a.serve_forever, daemon=True).start()
        threading.Thread(target=up_b.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                home, data_dir = root / "h", root / "d"
                upsert_account(data_dir, {"id": "px-a", "name": "Proxy A", "provider": "openai", "kind": "newapi_proxy", "priority": 1, "base_url": f"http://127.0.0.1:{up_a.server_port}", "api_key": "sk-key-aaaa-1111"}, home_dir=home)
                upsert_account(data_dir, {"id": "px-b", "name": "Proxy B", "provider": "openai", "kind": "newapi_proxy", "priority": 2, "base_url": f"http://127.0.0.1:{up_b.server_port}", "api_key": "sk-key-bbbb-2222"}, home_dir=home)
                pin_account(data_dir, "px-a", routing_mode="global_sticky", home_dir=home)

                mcp = UsageMcpServer(data_dir=data_dir, home_dir=home)
                ctx = {"data_dir": data_dir, "load_pool": lambda d: load_pool(d, home_dir=home), "save_pool": save_pool, "get_secret": get_secret}
                gw = create_web_server("127.0.0.1", 0, mcp.handle_tool_call, _assemble_ui_html, ctx)
                threading.Thread(target=gw.serve_forever, daemon=True).start()
                gw_base = f"http://127.0.0.1:{gw.server_port}"
                try:
                    st, hdrs, html = _http_call(f"{gw_base}/")
                    self.assertEqual(st, 200)
                    self.assertIn("AgyPoolView", html.decode("utf-8"))
                    self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

                    st, hdrs, raw = _http_call(f"{gw_base}/api/rpc", "POST", {"name": "open_usage_dashboard", "arguments": {"period": "week"}},
                                               {"Origin": f"http://localhost:{gw.server_port}"})
                    self.assertEqual((st, hdrs.get("x-content-type-options")), (200, "nosniff"))
                    self.assertIn("pool", json.loads(raw)["structuredContent"])

                    st_csrf, _, _ = _http_call(f"{gw_base}/api/rpc", "POST", {"name": "open_usage_dashboard"}, {"Origin": "https://evil.example.com"})
                    self.assertEqual(st_csrf, 403)
                    st_host, _, _ = _http_call(f"{gw_base}/api/rpc", "POST", {"name": "open_usage_dashboard"}, {"Host": "evil.example.com"})
                    self.assertEqual(st_host, 403)

                    # global_sticky pinned to px-a -> gets 429 and sets cooldown_until
                    st_s, _, _ = _http_call(f"{gw_base}/v1/chat/completions", "POST", {"model": "gpt-5.6", "messages": []})
                    self.assertEqual(st_s, 429)
                    pool_after = load_pool(data_dir, home_dir=home)
                    px_a = next(a for a in pool_after["accounts"] if a["id"] == "px-a")
                    self.assertGreater(px_a["cooldown_until"], time.time())

                    # Reset cooldown and switch to priority_failover -> A returns 429, auto-cools, fails over to B -> 200
                    px_a["cooldown_until"] = 0.0
                    pool_after["routing_mode"] = "priority_failover"
                    save_pool(data_dir, pool_after)
                    st_f, _, body_f = _http_call(f"{gw_base}/v1/chat/completions", "POST", {"model": "gpt-5.6", "messages": []})
                    self.assertEqual(st_f, 200)
                    res_f = json.loads(body_f)
                    self.assertEqual((res_f["upstream"], res_f["auth"]), ("b", "Bearer sk-key-bbbb-2222"))
                finally:
                    gw.shutdown()
                    gw.server_close()
        finally:
            up_a.shutdown()
            up_b.shutdown()
            up_a.server_close()
            up_b.server_close()

    def test_mcp_stdio_pool_tools_lifecycle(self) -> None:
        up = _MockUpstreamServer("mcp-up", mode="ok")
        threading.Thread(target=up.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                home, data_dir = root / "h", root / "d"
                (home / ".claude").mkdir(parents=True)
                future_3h = datetime.fromtimestamp(time.time() + 10800, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                reqs = [
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                        "name": "sync_antigravity_quotas",
                        "arguments": {"models": ["gemini-4-carbon-high", "claude-sonnet-4-6"],
                                      "quotas": {"gemini-4-carbon-high": {"quota_remaining": "98%", "quota_resets": future_3h},
                                                 "claude-sonnet-4-6": {"quota_remaining": "41%", "quota_resets": "2099-01-01T00:00:00Z"}}},
                    }},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                        "name": "app_upsert_account",
                        "arguments": {"id": "proxy-1", "name": "My Proxy", "provider": "claude", "kind": "newapi_proxy",
                                      "base_url": f"http://127.0.0.1:{up.server_port}", "api_key": "sk-mcp-secret-9999"},
                    }},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "app_pin_account", "arguments": {"account_id": "proxy-1"}}},
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "app_refresh_pool", "arguments": {"account_id": "proxy-1"}}},
                ]
                env = {**os.environ, "AGY_DISABLE_KEYCHAIN": "1"}
                proc = subprocess.run([sys.executable, str(SERVER_DIR / "main.py"), "--data-dir", str(data_dir), "--home-dir", str(home)],
                                      input="\n".join(json.dumps(r) for r in reqs) + "\n", text=True, capture_output=True, check=True, env=env)
                resps = {json.loads(line)["id"]: json.loads(line)["result"] for line in proc.stdout.splitlines() if line.strip()}
                tool_names = {t["name"] for t in resps[1]["tools"]}
                self.assertTrue({"sync_antigravity_quotas", "app_refresh_pool", "app_upsert_account", "app_delete_account", "app_pin_account", "app_set_pool_prefs", "app_rebuild_all_time"} <= tool_names)

                pool2 = resps[2]["structuredContent"]["pool"]
                gem_acc = next(a for a in pool2["accounts"] if a["id"] == "agy-default")
                self.assertEqual(gem_acc["last_quota"]["pct_5h_remaining"], 98.0)

                pool3 = resps[3]["structuredContent"]["pool"]
                p1 = next(a for a in pool3["accounts"] if a["id"] == "proxy-1")
                self.assertNotIn("api_key", p1)
                self.assertNotIn("sk-mcp-secret-9999", json.dumps(resps[3]))
                self.assertEqual(p1["last_quota"]["balance_pct_remaining"], 75.0)
                self.assertIn("launch_cmd", p1["commands"])

                self.assertEqual(resps[4]["structuredContent"]["pool"]["pinned_account_id"], "proxy-1")
                self.assertEqual(stat.S_IMODE((home / ".agent-accounts" / "active.env").stat().st_mode), 0o600)
                self.assertEqual(resps[5]["structuredContent"]["pool"]["pool_summary"]["pinned_count"], 2)
        finally:
            up.shutdown()
            up.server_close()

    def test_antigravity_weekly_window_and_manual_web_quota_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "h", root / "d"
            (home / ".claude").mkdir(parents=True)
            future_5h = datetime.fromtimestamp(time.time() + 3600 * 4, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            future_2d = datetime.fromtimestamp(time.time() + 86400 * 2 + 3600 * 5, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            save_live_antigravity_quotas(data_dir, {
                "models": ["gemini-4-carbon-high", "claude-sonnet-4-6"],
                "quotas": {
                    "gemini-4-carbon-high": {"quota_remaining": "85%", "quota_resets": future_5h},
                    "claude-sonnet-4-6": {"quota_remaining": "41%", "quota_resets": future_2d},
                },
            })
            upsert_account(data_dir, {
                "id": "claude-pro-web", "name": "Claude Pro Web", "provider": "claude", "kind": "cli_profile",
                "tier": "PRO", "surface": "WEB",
                "manual_quota": {"pct_5h_remaining": 100.0, "reset_5h_label": "0% used", "pct_week_remaining": 100.0, "reset_week_label": "Fri 17:00"},
            }, home_dir=home)
            pool = refresh_pool_quotas(data_dir, load_pool(data_dir, home_dir=home), get_secret, home_dir=home)
            by_id = {a["id"]: a["last_quota"] for a in pool["accounts"]}
            self.assertEqual(by_id["agy-default"]["pct_5h_remaining"], 85.0)
            self.assertEqual(by_id["agy-claude-pool"]["pct_week_remaining"], 41.0)
            self.assertEqual(by_id["agy-claude-pool"]["pct_5h_remaining"], 100.0)
            self.assertEqual((by_id["claude-pro-web"]["mode"], by_id["claude-pro-web"]["pct_week_remaining"], by_id["claude-pro-web"]["reset_week_label"]),
                             ("window_rings", 100.0, "Fri 17:00"))


if __name__ == "__main__":
    unittest.main()
