"""Unit, regression, and MCP stdio integration tests for plugins/agy-usage."""

from __future__ import annotations

import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "plugins" / "agy-usage" / "server"
sys.path.insert(0, str(SERVER_DIR))

from attribution import normalize_project_path  # noqa: E402
from pricing import compute_step_cost, load_settings  # noqa: E402
from scanner import build_snapshot, compute_window_bounds  # noqa: E402


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _create_mock_db(db_path: Path, rows: list[tuple]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id text PRIMARY KEY, title text, workspace_uris text, project_id text, parent_conversation_id text, "
        "step_count integer DEFAULT 0, last_modified_time text DEFAULT '', source text DEFAULT '')"
    )
    if rows and len(rows[0]) == 8:
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, title, workspace_uris, project_id, parent_conversation_id, step_count, last_modified_time, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows,
        )
    else:
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, title, workspace_uris, project_id, parent_conversation_id) "
            "VALUES (?, ?, ?, ?, ?)", rows,
        )
    conn.commit()
    conn.close()


def _create_codex_db(db_path: Path, rows: list[tuple[str, str, str, str, str, int, int]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE threads ("
        "id text PRIMARY KEY, rollout_path text, cwd text, title text, model text, created_at integer, tokens_used integer)"
    )
    conn.executemany("INSERT INTO threads (id, rollout_path, cwd, title, model, created_at, tokens_used) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


class AgyUsageTests(unittest.TestCase):
    def test_pricing_and_200k_tier_boundary(self) -> None:
        tier_lo, cost_lo = compute_step_cost(model_id="gemini-4-carbon-high", uncached_input=100_000, cache_read=100_000, output=10_000)
        self.assertEqual(tier_lo, "gemini_pro_standard")
        self.assertAlmostEqual(cost_lo, 0.20 + 0.02 + 0.12, places=6)

        tier_hi, cost_hi = compute_step_cost(model_id="gemini-4-carbon-high", uncached_input=150_000, cache_read=100_000, output=10_000)
        self.assertEqual(tier_hi, "gemini_pro_high_ctx")
        self.assertAlmostEqual(cost_hi, 0.60 + 0.04 + 0.18, places=6)

        tier_cs, cost_cs = compute_step_cost(model_id="claude-sonnet-4-6", uncached_input=100_000, cache_read=1_000_000, cache_write_1h=100_000, output=10_000)
        self.assertEqual(tier_cs, "claude_sonnet")
        self.assertAlmostEqual(cost_cs, 0.30 + 0.30 + 0.60 + 0.15, places=6)

        tier_glm, _ = compute_step_cost(model_id="glm-5-turbo", uncached_input=1_000_000)
        self.assertEqual(tier_glm, "glm")

    def test_worktree_and_git_root_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            repo = home / "workspace" / "billing-api"
            sub = repo / "src" / "handlers"
            sub.mkdir(parents=True)
            (repo / ".git").mkdir()

            p_sub = normalize_project_path(f"file://{sub}", home_dir=home)
            assert p_sub is not None
            self.assertEqual((p_sub.name, p_sub.path), ("billing-api", "~/workspace/billing-api"))

            wt = home / ".agent-worktrees" / "billing-api" / "feat-cache"
            wt.mkdir(parents=True)
            p_wt = normalize_project_path(str(wt), home_dir=home)
            assert p_wt is not None
            self.assertEqual(p_wt.name, "billing-api")

            codex_scratch = home / "Documents" / "Codex" / "2026-09-03" / "morning-brief"
            codex_scratch.mkdir(parents=True)
            p_cx = normalize_project_path(str(codex_scratch), home_dir=home)
            assert p_cx is not None
            self.assertEqual(p_cx.name, "Scratch / Ephemeral")

    def test_multi_harness_dedup_split_and_subagent_rollup(self) -> None:
        now_ts = 1_795_500_000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "mock-home", root / "plugin-data"
            agy = home / ".gemini" / "antigravity"
            repo_a, repo_b = home / "alpha", home / "beta"
            (repo_a / ".git").mkdir(parents=True)
            (repo_b / ".git").mkdir(parents=True)

            _create_mock_db(
                agy / "conversation_summaries.db",
                [("conv-parent", "Multi-repo task", json.dumps([f"file://{repo_a}", f"file://{repo_b}"]), "proj-1", ""),
                 ("conv-child", "Subagent worker", "", "proj-1", "conv-parent")],
            )
            _write_jsonl(agy / "brain" / "conv-parent" / ".system_generated" / "logs" / "transcript.jsonl",
                         [{"created_at": _iso(now_ts - 3600), "model": "gemini-flash-worker-agy", "input_tokens": 1_000_000, "cache_read_tokens": 0, "output_tokens": 0}])
            _write_jsonl(agy / "brain" / "conv-child" / ".system_generated" / "logs" / "transcript.jsonl",
                         [{"created_at": _iso(now_ts - 1800), "model": "gemini-flash-worker-agy", "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 1_000_000}])
            _write_jsonl(home / ".claude" / "projects" / "alpha" / "sess-1.jsonl", [
                {"timestamp": _iso(now_ts - 1200), "cwd": str(repo_a), "message": {"id": "msg_1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 100_000, "cache_read_input_tokens": 0, "output_tokens": 10}}},
                {"timestamp": _iso(now_ts - 1190), "cwd": str(repo_a), "message": {"id": "msg_1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 1_000_000, "cache_read_input_tokens": 0, "output_tokens": 0}}},
            ])
            _write_jsonl(home / ".codex" / "sessions" / "2026" / "11" / "rollout-1.jsonl", [
                {"timestamp": _iso(now_ts - 900), "type": "session_meta", "payload": {"cwd": str(repo_b), "model": "gpt-5.6-sol"}},
                {"timestamp": _iso(now_ts - 850), "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 100_000, "cached_input_tokens": 0, "output_tokens": 0, "total_tokens": 100_000}}}},
                {"timestamp": _iso(now_ts - 800), "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 1_000_000, "cached_input_tokens": 0, "output_tokens": 0, "total_tokens": 1_000_000}}}},
            ])

            snap_agy = build_snapshot(data_dir=data_dir, home_dir=home, period="week", include_external_harnesses=False, now_ts=now_ts)
            self.assertAlmostEqual(snap_agy["totals"]["cost_usd"], 4.50, places=4)
            by_name = {p["name"]: p for p in snap_agy["projects"]}
            self.assertAlmostEqual(by_name["alpha"]["cost_usd"], 2.25, places=4)
            self.assertAlmostEqual(by_name["beta"]["cost_usd"], 2.25, places=4)

            snap_all = build_snapshot(data_dir=data_dir, home_dir=home, period="week", include_external_harnesses=True, now_ts=now_ts)
            self.assertAlmostEqual(snap_all["totals"]["cost_usd"], 8.75, places=4)
            self.assertAlmostEqual(snap_all["quota"]["weekly_spent_usd"], 4.50, places=4)
            self.assertAlmostEqual(sum(p["cost_usd"] for p in snap_all["projects"]), snap_all["totals"]["cost_usd"], places=4)

    def test_fixed_week_window_bounds(self) -> None:
        wed_ict = datetime(2026, 11, 18, 5, 0, 0, tzinfo=timezone.utc).timestamp()
        bounds = compute_window_bounds({"window_mode": "fixed_week", "reset_weekday": 0, "reset_hour": 0, "timezone": "Asia/Ho_Chi_Minh"}, now_ts=wed_ict)
        expected_mon = datetime(2026, 11, 15, 17, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertAlmostEqual(bounds["week_start"], expected_mon, places=1)

    def test_mcp_stdio_lifecycle_and_calibration(self) -> None:
        now_ts = datetime.now(timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir, repo = root / "home", root / "data", root / "home" / "demo-app"
            (repo / ".git").mkdir(parents=True)
            _write_jsonl(home / ".gemini" / "antigravity" / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl",
                         [{"created_at": _iso(now_ts - 600), "model": "gemini-4-carbon-high", "input_tokens": 500_000, "cache_read_tokens": 0, "output_tokens": 0}])
            _create_mock_db(home / ".gemini" / "antigravity" / "conversation_summaries.db", [("c1", "Demo build", json.dumps([f"file://{repo}"]), "p1", "")])

            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://agy-usage/dashboard.html"}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "open_usage_dashboard", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "app_calibrate_quota", "arguments": {"current_quota_pct": 10}}},
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "app_save_settings", "arguments": {"currency": "VND"}}},
            ]
            proc = subprocess.run([sys.executable, str(SERVER_DIR / "main.py"), "--data-dir", str(data_dir), "--home-dir", str(home)],
                                  input="\n".join(json.dumps(r) for r in reqs) + "\n", text=True, capture_output=True, check=True)
            responses = {json.loads(line)["id"]: json.loads(line) for line in proc.stdout.splitlines() if line.strip()}
            self.assertEqual(len(responses), 7)
            self.assertEqual(responses[1]["result"]["serverInfo"]["name"], "agy-usage")
            html_txt = responses[4]["result"]["contents"][0]["text"]
            self.assertEqual(responses[4]["result"]["contents"][0]["mimeType"], "text/html;profile=mcp-app")
            self.assertIn("ui/initialize", html_txt)
            self.assertIn("AgyPoolView", html_txt)
            self.assertEqual(responses[5]["result"]["structuredContent"]["settings"]["currency"], "USD")
            self.assertIn("pool", responses[5]["result"]["structuredContent"])
            self.assertAlmostEqual(responses[6]["result"]["structuredContent"]["quota"]["weekly_cap_usd"], 20.0, places=2)
            self.assertEqual(responses[7]["result"]["structuredContent"]["settings"]["currency"], "VND")
            self.assertEqual(load_settings(data_dir)["currency"], "VND")

    def test_zero_spend_calibration_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc = subprocess.run(
                [sys.executable, str(SERVER_DIR / "main.py"), "--data-dir", str(root / "d"), "--home-dir", str(root / "h")],
                input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "app_calibrate_quota", "arguments": {"current_quota_pct": 25}}}) + "\n",
                text=True, capture_output=True, check=True,
            )
            self.assertTrue(json.loads(proc.stdout.strip())["result"]["isError"])

    def test_antigravity_missing_model_and_model_selection_recovery(self) -> None:
        now_ts = 1_795_500_000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "h", root / "d"
            repo = home / "app"
            (repo / ".git").mkdir(parents=True)
            _create_mock_db(home / ".gemini" / "antigravity" / "conversation_summaries.db", [("c-ms", "Model Sel", json.dumps([f"file://{repo}"]), "p1", "")])
            _write_jsonl(home / ".gemini" / "antigravity" / "brain" / "c-ms" / ".system_generated" / "logs" / "transcript.jsonl", [
                {"type": "USER_INPUT", "content": "<USER_SETTINGS_CHANGE> User changed setting `Model Selection` from Gemini 3 to Gemini 4 Argon (High)."},
                {"created_at": _iso(now_ts - 900), "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 0},
                {"type": "USER_INPUT", "content": "<USER_SETTINGS_CHANGE> User changed setting `Model Selection` from Gemini 4 Argon (High) to Orchestrator (Carbon)."},
                {"created_at": _iso(now_ts - 600), "input_tokens": 50_000, "cache_read_tokens": 0, "output_tokens": 0},
                {"created_at": _iso(now_ts - 300), "model": "claude-sonnet-4-6", "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 0},
                {"created_at": _iso(now_ts - 120), "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 0},
            ])
            snap = build_snapshot(data_dir=data_dir, home_dir=home, period="all", include_external_harnesses=False, now_ts=now_ts)
            by_model = {m["model"]: m for m in snap["models"]}
            self.assertIn("gemini-4-argon-high", by_model)
            self.assertIn("gemini-pro-orchestrator", by_model)
            self.assertEqual(by_model["claude-sonnet-4-6"]["uncached_input"], 200_000)
            self.assertAlmostEqual(snap["totals"]["cost_usd"], 0.20 + 0.10 + 0.60, places=4)

    def test_claude_archives_delta_without_double_counting(self) -> None:
        now_ts = 1_795_500_000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "h", root / "d"
            repo = home / "web"
            (repo / ".git").mkdir(parents=True)
            _write_jsonl(home / ".claude" / "projects" / "web" / "s1.jsonl", [
                {"timestamp": _iso(now_ts - 600), "cwd": str(repo), "message": {"id": "m1", "model": "claude-sonnet-4-6", "usage": {"input_tokens": 100_000, "cache_read_input_tokens": 0, "output_tokens": 10_000}}}
            ])
            (home / ".claude.json").write_text(json.dumps({
                "projects": {str(repo): {"lastStartTime": _iso(now_ts - 5000), "lastModelUsage": {
                    "claude-sonnet-4-6": {"inputTokens": 300_000, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0, "outputTokens": 20_000}
                }}}
            }), encoding="utf-8")
            (home / ".claude" / "stats-cache.json").parent.mkdir(parents=True, exist_ok=True)
            (home / ".claude" / "stats-cache.json").write_text(json.dumps({
                "firstSessionDate": "2026-07-01T00:00:00Z",
                "dailyModelTokens": [{"date": "2026-07-15", "tokensByModel": {"claude-sonnet-4-6": 1000}}],
                "modelUsage": {"claude-sonnet-4-6": {"inputTokens": 500_000, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0, "outputTokens": 30_000}},
            }), encoding="utf-8")

            snap = build_snapshot(data_dir=data_dir, home_dir=home, period="all", include_external_harnesses=True, now_ts=now_ts)
            self.assertEqual(snap["totals"]["uncached_input"], 500_000)
            self.assertEqual(snap["totals"]["output"], 30_000)
            by_name = {p["name"]: p for p in snap["projects"]}
            self.assertEqual(by_name["web"]["uncached_input"], 300_000)
            self.assertEqual(by_name["web"]["output"], 20_000)

    def test_codex_sqlite_enrichment_and_missing_rollout_recovery(self) -> None:
        now_ts = 1_795_500_000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "h", root / "d"
            repo_a, repo_b = home / "svc-a", home / "svc-b"
            (repo_a / ".git").mkdir(parents=True)
            (repo_b / ".git").mkdir(parents=True)
            arch = home / ".codex" / "archived_sessions" / "2026" / "rollout-tid11111.jsonl"
            _write_jsonl(arch, [
                {"timestamp": _iso(now_ts - 300), "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 100_000, "cached_input_tokens": 0, "output_tokens": 10_000, "total_tokens": 110_000}}}}
            ])
            _create_codex_db(home / ".codex" / "state_5.sqlite", [
                ("tid11111", str(arch), str(repo_a), "Enriched Archived", "gpt-5.6", int(now_ts - 300), 110_000),
                ("tid22222", str(home / ".codex" / "sessions" / "gone.jsonl"), str(repo_b), "Deleted Rollout", "gpt-5.6", int(now_ts - 86400 * 40), 1_000_000),
            ])
            snap = build_snapshot(data_dir=data_dir, home_dir=home, period="all", include_external_harnesses=True, now_ts=now_ts)
            by_name = {p["name"]: p for p in snap["projects"]}
            self.assertIn("svc-a", by_name)
            self.assertIn("svc-b", by_name)
            self.assertEqual(by_name["svc-b"]["total_tokens"], 1_000_000)

    def test_monthly_series_project_cap_and_collect_all_time_cli(self) -> None:
        now_ts = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        aug_ts = datetime(2026, 8, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "h", root / "d"
            db_rows = []
            for idx in range(65):
                repo = home / f"repo-{idx:02d}"
                (repo / ".git").mkdir(parents=True)
                cid = f"c-{idx:02d}"
                db_rows.append((cid, f"Task {idx}", json.dumps([f"file://{repo}"]), f"p-{idx}", ""))
                ts = aug_ts if idx == 0 else now_ts - 3600
                _write_jsonl(home / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl",
                             [{"created_at": _iso(ts), "model": "gemini-4-carbon-high", "input_tokens": 100_000 + idx, "cache_read_tokens": 0, "output_tokens": 10_000}])
            _create_mock_db(home / ".gemini" / "antigravity" / "conversation_summaries.db", db_rows)

            snap = build_snapshot(data_dir=data_dir, home_dir=home, period="all", include_external_harnesses=True, now_ts=now_ts)
            self.assertEqual(len(snap["projects"]), 60)
            self.assertEqual([m["date"] for m in snap["monthly_series"]], ["2026-08", "2026-11"])

            exp_json, exp_csv = root / "out" / "report.json", root / "out" / "report.csv"
            proc = subprocess.run(
                [sys.executable, str(SERVER_DIR / "collect_all_time.py"), "--data-dir", str(data_dir), "--home-dir", str(home), "--rebuild", "--json", "--export", str(exp_json), "--csv", str(exp_csv)],
                text=True, capture_output=True, check=True,
            )
            rep = json.loads(proc.stdout)
            self.assertEqual(rep["grand_totals"]["conversations"], 65)
            self.assertEqual(sorted(rep["monthly_series"].keys()), ["2026-08", "2026-11"])
            self.assertTrue((data_dir / "all_time_report.json").is_file() and exp_json.is_file() and exp_csv.is_file())
            with exp_csv.open(encoding="utf-8") as fh:
                self.assertEqual(next(csv.reader(fh))[0], "section")

    def test_ide_overview_estimation_and_cross_surface_dedup(self) -> None:
        ide_ts = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        app_ts = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "h", root / "d"
            repo = home / "legacy-ide"
            (repo / ".git").mkdir(parents=True)
            _create_mock_db(home / ".gemini" / "antigravity-ide" / "conversation_summaries.db", [
                ("ide-1", "Old IDE Task", json.dumps([f"file://{repo}"]), "p1", "", 4, _iso(ide_ts), "IDE"),
                ("dup-1", "Dup Task", json.dumps([f"file://{repo}"]), "p1", "", 4, _iso(app_ts), "IDE"),
            ])
            _write_jsonl(home / ".gemini" / "antigravity-ide" / "brain" / "ide-1" / ".system_generated" / "logs" / "overview.txt", [
                {"type": "USER_INPUT", "created_at": _iso(ide_ts), "content": "<USER_SETTINGS_CHANGE> User changed setting `Model Selection` from Gemini 3 to Claude Opus 4."},
                {"type": "PLANNER_RESPONSE", "created_at": _iso(ide_ts + 10), "thinking": "x" * 400, "content": "ok " * 100},
                {"type": "USER_INPUT", "created_at": _iso(ide_ts + 20), "content": "<USER_SETTINGS_CHANGE> User changed setting `Model Selection` from Claude Opus 4 to Gemini 3."},
                {"type": "PLANNER_RESPONSE", "created_at": _iso(ide_ts + 30), "content": "y" * 800},
            ])
            _write_jsonl(home / ".gemini" / "antigravity-ide" / "brain" / "dup-1" / ".system_generated" / "logs" / "overview.txt", [
                {"type": "PLANNER_RESPONSE", "created_at": _iso(app_ts), "content": "z" * 400},
            ])
            _write_jsonl(home / ".gemini" / "antigravity" / "brain" / "dup-1" / ".system_generated" / "logs" / "transcript.jsonl", [
                {"created_at": _iso(app_ts), "model": "gemini-4-carbon-high", "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 0},
            ])

            snap = build_snapshot(data_dir=data_dir, home_dir=home, period="all", include_external_harnesses=False, now_ts=app_ts + 3600)
            by_model = {m["model"]: m for m in snap["models"]}
            self.assertIn("claude-opus-4-6", by_model)
            self.assertIn("gemini-3-pro", by_model)
            self.assertGreater(by_model["gemini-3-pro"]["cache_read"], 0)
            self.assertIn("antigravity-ide", snap["by_harness"])
            self.assertEqual(snap["precision"]["exact_conversations"], 1)
            self.assertEqual(snap["precision"]["estimated_conversations"], 1)
            self.assertEqual(by_model["gemini-4-carbon-high"]["uncached_input"], 100_000)

    def test_pruned_db_step_recovery_and_exact_only_filtering(self) -> None:
        now_ts = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, data_dir = root / "h", root / "d"
            repo = home / "core-app"
            (repo / ".git").mkdir(parents=True)
            _write_jsonl(home / ".gemini" / "antigravity" / "brain" / "c-exact" / ".system_generated" / "logs" / "transcript.jsonl", [
                {"created_at": _iso(now_ts - 600), "model": "gemini-4-carbon-high", "input_tokens": 100_000, "cache_read_tokens": 0, "output_tokens": 0},
            ])
            _create_mock_db(home / ".gemini" / "antigravity" / "conversation_summaries.db", [
                ("c-exact", "Exact Live", json.dumps([f"file://{repo}"]), "p1", "", 1, _iso(now_ts - 600), ""),
                ("c-pruned-ide", "Pruned IDE", json.dumps([f"file://{repo}"]), "p1", "", 10, "2026-06-15T10:00:00Z", "IDE"),
                ("c-pruned-cli", "Pruned CLI", json.dumps([f"file://{repo}"]), "p1", "", 5, "2026-08-01T10:00:00Z", "CLI"),
                ("c-pruned-recent", "Pruned Recent", json.dumps([f"file://{repo}"]), "p1", "", 4, _iso(now_ts - 300), ""),
                ("c-sentinel", "Bad Date", json.dumps([f"file://{repo}"]), "p1", "", 20, "0001-01-01T00:00:00Z", ""),
            ])

            snap_all = build_snapshot(data_dir=data_dir, home_dir=home, period="all", include_external_harnesses=False, exact_only=False, now_ts=now_ts)
            self.assertFalse(snap_all["exact_only"])
            self.assertEqual(snap_all["precision"]["exact_conversations"], 1)
            self.assertEqual(snap_all["precision"]["estimated_conversations"], 3)
            self.assertIn("antigravity-ide", snap_all["by_harness"])
            self.assertIn("antigravity-cli", snap_all["by_harness"])
            # Quota weekly spend MUST stay strictly exact ($0.20 for 100k <=200k Gemini Pro), unpolluted by c-pruned-recent!
            self.assertAlmostEqual(snap_all["quota"]["weekly_spent_usd"], 0.20, places=4)

            snap_exact = build_snapshot(data_dir=data_dir, home_dir=home, period="all", include_external_harnesses=False, exact_only=True, now_ts=now_ts)
            self.assertTrue(snap_exact["exact_only"])
            self.assertEqual(snap_exact["precision"]["estimated_tokens"], 0)
            self.assertEqual(snap_exact["totals"]["conversations"], 1)

            proc = subprocess.run(
                [sys.executable, str(SERVER_DIR / "collect_all_time.py"), "--data-dir", str(data_dir), "--home-dir", str(home), "--rebuild", "--exact-only", "--json"],
                text=True, capture_output=True, check=True,
            )
            rep_ex = json.loads(proc.stdout)
            self.assertTrue(rep_ex["exact_only"])
            self.assertEqual(rep_ex["precision"]["estimated_conversations"], 0)
            self.assertEqual(rep_ex["grand_totals"]["conversations"], 1)


if __name__ == "__main__":
    unittest.main()
