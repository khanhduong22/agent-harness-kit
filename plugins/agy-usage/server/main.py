"""MCP stdio server, local HTTP web gateway, and CLI entrypoint for agy-usage."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from accounts import (  # noqa: E402
    build_account_commands,
    delete_account,
    get_secret,
    load_pool,
    pin_account,
    save_pool,
    set_pool_prefs,
    upsert_account,
)
from collect_all_time import build_all_time_report  # noqa: E402
from pricing import load_settings, save_settings  # noqa: E402
from quotas import (  # noqa: E402
    load_live_antigravity_quotas,
    probe_account_quota,
    refresh_pool_quotas,
    save_live_antigravity_quotas,
)
from scanner import build_snapshot  # noqa: E402
from web_gateway import run_web_server  # noqa: E402

APP_URI = "ui://agy-usage/dashboard.html"
UI_MIME_TYPE = "text/html;profile=mcp-app"
SUPPORTED_PROTOCOL_VERSION = "2025-06-18"
ALLOWED_SETTING_KEYS = {
    "weekly_cap_usd", "sprint_5h_cap_usd", "window_mode", "reset_weekday",
    "reset_hour", "timezone", "currency", "vnd_per_usd",
    "include_external_harnesses", "exact_only", "rate_overrides",
}


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n / 1_000:.1f}K" if n >= 1_000 else str(n)


def _format_summary_text(snap: Dict[str, Any]) -> str:
    t, q = snap["totals"], snap["quota"]
    vnd_rate = int(snap["settings"].get("vnd_per_usd") or 25500)
    cost_usd = float(t["cost_usd"])
    pr = snap.get("precision") or {}
    scope = "Antigravity+Claude+Codex" if snap["include_external_harnesses"] else "Antigravity only"
    lines = [
        f"Usage Snapshot ({snap['period']}, harnesses={scope}, exact_only={bool(snap.get('exact_only', False))})",
        f"- Total Cost: ${cost_usd:,.2f} (~{round(cost_usd * vnd_rate):,} VND) | Total Tokens: {_fmt_tokens(int(t['total_tokens']))} "
        f"(uncached {_fmt_tokens(int(t['uncached_input']))}, cache read {_fmt_tokens(int(t['cache_read']))}, output {_fmt_tokens(int(t['output']))})",
    ]
    if int(pr.get("estimated_tokens") or 0) > 0:
        lines.append(
            f"- Exact vs Estimated: exact={_fmt_tokens(int(pr.get('exact_tokens') or 0))} (${float(pr.get('exact_cost_usd') or 0):,.2f}, {int(pr.get('exact_conversations') or 0)} convs) | "
            f"estimated={_fmt_tokens(int(pr.get('estimated_tokens') or 0))} (${float(pr.get('estimated_cost_usd') or 0):,.2f}, {int(pr.get('estimated_conversations') or 0)} convs)"
        )
    lines.extend([
        f"- Antigravity Weekly Quota ({q['window_mode']}): {q['weekly_pct']}% used "
        f"(${q['weekly_spent_usd']:.2f} / ${q['weekly_cap_usd']:.2f}, remaining ${q['weekly_remaining_usd']:.2f}, projected {q['projected_weekly_pct']}%/wk)",
        f"- 5-Hour Sprint Window: ${q['sprint_5h_spent_usd']:.2f} / ${q['sprint_5h_cap_usd']:.2f} ({q['sprint_5h_pct']}%) | {_fmt_tokens(int(q['sprint_5h_tokens']))} tokens",
        "",
        "Top Projects:",
    ])
    for p in snap["projects"][:10]:
        pvnd = round(float(p["cost_usd"]) * vnd_rate)
        lines.append(f"- {p['name']}: ${p['cost_usd']:.2f} (~{pvnd:,} VND) | {_fmt_tokens(int(p['total_tokens']))} tokens | {p['conversations']} convs")
    if not snap["projects"]:
        lines.append("- No project usage recorded for this window.")
    return "\n".join(lines)


def _assemble_ui_html() -> str:
    ui_dir = Path(os.environ.get("AGY_USAGE_UI_DIR") or (PLUGIN_ROOT / "ui"))
    template = (ui_dir / "template.html").read_text(encoding="utf-8")
    css = "\n".join((ui_dir / f).read_text(encoding="utf-8") for f in ("styles.css", "pool.css"))
    js = "\n".join((ui_dir / f).read_text(encoding="utf-8") for f in ("pool.js", "app.js"))
    return template.replace("<!-- INLINE_CSS -->", f"<style>\n{css}\n</style>").replace("<!-- INLINE_JS -->", f"<script>\n{js}\n</script>")


def _tool_definitions() -> List[Dict[str, Any]]:
    period_prop = {"type": "string", "enum": ["week", "today", "30d", "all"], "description": "Window: week, today, 30d, or all."}
    ext_prop = {"type": "boolean", "description": "Include Claude Code and Codex logs alongside Antigravity."}
    exact_prop = {"type": "boolean", "description": "Exclude estimated pre-Oct-8 IDE and archive totals."}
    proj_prop = {"type": "string", "description": "Optional project slug or repository name filter."}
    common_props = {"period": period_prop, "include_external_harnesses": ext_prop, "exact_only": exact_prop, "project": proj_prop}
    s, b, n, o = {"type": "string"}, {"type": "boolean"}, {"type": "number"}, {"type": "object"}
    app_meta = {"ui": {"visibility": ["app"]}}
    return [
        {
            "name": "open_usage_dashboard", "title": "Usage & Quota",
            "description": "Open the interactive Antigravity token spend, USD/VND cost, and multi-account quota dashboard.",
            "inputSchema": {"type": "object", "properties": common_props},
            "_meta": {
                "ui": {"resourceUri": APP_URI, "visibility": ["model", "app"]}, "ui/resourceUri": APP_URI,
                "com.google.antigravity/ui": {"entrypoints": [{"type": "aux_pane", "title": "Usage & Quota"}, {"type": "global", "title": "Usage & Quota"}]},
            },
        },
        {
            "name": "query_project_usage", "title": "Query Project Usage",
            "description": "Inspect token consumption, estimated USD/VND cost, model mix, and conversations for a specific project.",
            "inputSchema": {"type": "object", "properties": common_props},
            "_meta": {"ui": {"resourceUri": APP_URI, "visibility": ["model", "app"]}, "ui/resourceUri": APP_URI},
        },
        {
            "name": "sync_antigravity_quotas", "title": "Sync Antigravity Quotas",
            "description": "Persist live Antigravity model quotas and refresh Antigravity live pool accounts.",
            "inputSchema": {"type": "object", "required": ["quotas"], "properties": {"models": {"type": "array", "items": s}, "display_names": o, "quotas": o, **common_props}},
            "_meta": {"ui": {"visibility": ["model", "app"]}},
        },
        {"name": "app_refresh_dashboard", "title": "Refresh Dashboard", "description": "Internal UI tool to refresh snapshot.", "inputSchema": {"type": "object", "properties": common_props}, "_meta": app_meta},
        {
            "name": "app_calibrate_quota", "title": "Calibrate Weekly Quota",
            "description": "Back-solve weekly USD cap from current Antigravity quota percentage.",
            "inputSchema": {"type": "object", "required": ["current_quota_pct"], "properties": {"current_quota_pct": {"type": "number", "minimum": 0.1, "maximum": 100.0}, **common_props}},
            "_meta": app_meta,
        },
        {
            "name": "app_save_settings", "title": "Save Settings",
            "description": "Persist currency, weekly cap, window reset, and model rate overrides.",
            "inputSchema": {"type": "object", "properties": {"weekly_cap_usd": n, "sprint_5h_cap_usd": n, "window_mode": {"type": "string", "enum": ["rolling_7d", "fixed_week"]}, "reset_weekday": {"type": "integer"}, "reset_hour": {"type": "integer"}, "timezone": s, "currency": {"type": "string", "enum": ["USD", "VND", "BOTH"]}, "vnd_per_usd": n, "include_external_harnesses": b, "exact_only": b, "rate_overrides": o, "period": period_prop}},
            "_meta": app_meta,
        },
        {"name": "app_refresh_pool", "title": "Refresh Account Pool", "description": "Probe quota/balance/spend caps for one or all enabled pool accounts.", "inputSchema": {"type": "object", "properties": {"account_id": s, **common_props}}, "_meta": app_meta},
        {
            "name": "app_upsert_account", "title": "Upsert Pool Account",
            "description": "Create or update an AI account in the pool and probe its initial quota.",
            "inputSchema": {"type": "object", "properties": {"id": s, "name": s, "provider": s, "kind": s, "tier": s, "surface": s, "enabled": b, "priority": {"type": "integer"}, "base_url": s, "profile_dir": s, "api_key": s, "limits": o, **common_props}},
            "_meta": app_meta,
        },
        {"name": "app_delete_account", "title": "Delete Pool Account", "description": "Delete an account and its stored secret from the pool.", "inputSchema": {"type": "object", "required": ["account_id"], "properties": {"account_id": s, **common_props}}, "_meta": app_meta},
        {"name": "app_pin_account", "title": "Pin Pool Account", "description": "Pin an active account and write 0600 active.env.", "inputSchema": {"type": "object", "required": ["account_id"], "properties": {"account_id": s, "routing_mode": s, **common_props}}, "_meta": app_meta},
        {"name": "app_set_pool_prefs", "title": "Set Pool Preferences", "description": "Update pool routing_mode and ui_lang.", "inputSchema": {"type": "object", "properties": {"routing_mode": s, "ui_lang": s, **common_props}}, "_meta": app_meta},
        {"name": "app_rebuild_all_time", "title": "Rebuild All-Time Cache", "description": "Clear scan cache v3 and rebuild all-time usage report.", "inputSchema": {"type": "object", "properties": common_props}, "_meta": app_meta},
    ]


class UsageMcpServer:
    """Minimal zero-dependency MCP stdio server implementing SEP-1865 UI resources and pool RPC."""

    def __init__(self, data_dir: Path, home_dir: Optional[Path] = None) -> None:
        self.data_dir = data_dir
        self.home_dir = home_dir

    def _enrich_pool(self, snap: Dict[str, Any], *, refresh_live: bool = False) -> Dict[str, Any]:
        pool = load_pool(self.data_dir, home_dir=self.home_dir)
        live_quotas = load_live_antigravity_quotas(self.data_dir)
        live_ts = float(live_quotas.get("updated_at") or 0.0)
        dirty = False
        for acc in pool["accounts"]:
            lq = acc.get("last_quota")
            checked = float(lq.get("checked_at") or 0.0) if isinstance(lq, dict) else 0.0
            if acc.get("kind") == "antigravity_live" and (refresh_live or lq is None or live_ts > checked):
                acc["last_quota"] = probe_account_quota(acc, "", data_dir=self.data_dir, usage_snap=snap, home_dir=self.home_dir)
                dirty = True
            elif acc.get("kind") == "cli_profile" and lq is None:
                acc["last_quota"] = probe_account_quota(acc, get_secret(self.data_dir, acc["id"]), data_dir=self.data_dir, usage_snap=snap, home_dir=self.home_dir)
                dirty = True
        if dirty:
            pool = save_pool(self.data_dir, pool)
        pool = refresh_pool_quotas(self.data_dir, pool, get_secret, usage_snap=snap, account_id="__none__", home_dir=self.home_dir)
        out_accounts = []
        for acc in pool["accounts"]:
            clean = {k: v for k, v in acc.items() if k != "api_key"}
            clean["commands"] = build_account_commands(clean)
            out_accounts.append(clean)
        return {**pool, "accounts": out_accounts, "live_quotas": live_quotas}

    def _snapshot_result(self, period: str, ext_flag: Optional[bool], proj_arg: Optional[str], text: Optional[str] = None, *, refresh_live: bool = False, exact_flag: Optional[bool] = None) -> Dict[str, Any]:
        snap = build_snapshot(data_dir=self.data_dir, home_dir=self.home_dir, period=period, include_external_harnesses=ext_flag, exact_only=exact_flag, project_filter=proj_arg)
        snap["pool"] = self._enrich_pool(snap, refresh_live=refresh_live)
        return {"content": [{"type": "text", "text": text or _format_summary_text(snap)}], "structuredContent": snap}

    def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        period = str(args.get("period") or "week")
        ext_arg, exact_arg = args.get("include_external_harnesses"), args.get("exact_only")
        ext_flag = ext_arg if isinstance(ext_arg, bool) else None
        exact_flag = exact_arg if isinstance(exact_arg, bool) else None
        proj_arg = str(args.get("project") or "").strip() or None
        try:
            return self._dispatch_tool(name, args, period, ext_flag, exact_flag, proj_arg)
        except ValueError as exc:
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}

    def _dispatch_tool(self, name: str, args: Dict[str, Any], period: str, ext_flag: Optional[bool], exact_flag: Optional[bool], proj_arg: Optional[str]) -> Dict[str, Any]:
        if name in ("open_usage_dashboard", "query_project_usage", "app_refresh_dashboard"):
            return self._snapshot_result(period, ext_flag, proj_arg, exact_flag=exact_flag)
        if name == "app_calibrate_quota":
            raw_pct = args.get("current_quota_pct")
            if not isinstance(raw_pct, (int, float)) or float(raw_pct) <= 0 or float(raw_pct) > 100:
                return {"isError": True, "content": [{"type": "text", "text": "current_quota_pct must be between 0.1 and 100."}]}
            pct = float(raw_pct)
            base = build_snapshot(data_dir=self.data_dir, home_dir=self.home_dir, period="week", include_external_harnesses=False, exact_only=True)
            agy_week = float(base["quota"]["weekly_spent_usd"])
            if agy_week <= 0.0:
                return {"isError": True, "content": [{"type": "text", "text": "Cannot calibrate while current-window Antigravity spend is $0.00. Set Weekly Cap manually or wait for activity."}]}
            new_cap = max(0.10, round(agy_week / (pct / 100.0), 2))
            save_settings(self.data_dir, {"weekly_cap_usd": new_cap, "calibration": {"pct": round(pct, 1), "spend_at_calibration_usd": round(agy_week, 4), "calibrated_at": datetime.now(timezone.utc).isoformat()}})
            return self._snapshot_result(period, ext_flag, proj_arg, text=f"Calibrated weekly cap to ${new_cap:.2f} from {pct:.1f}% Antigravity usage.", exact_flag=exact_flag)
        if name == "app_save_settings":
            saved = save_settings(self.data_dir, {k: v for k, v in args.items() if k in ALLOWED_SETTING_KEYS})
            return self._snapshot_result(period, saved["include_external_harnesses"], proj_arg, text="Settings updated.", exact_flag=saved["exact_only"])
        if name == "sync_antigravity_quotas":
            save_live_antigravity_quotas(self.data_dir, args)
            return self._snapshot_result(period, ext_flag, proj_arg, text="Live Antigravity quotas synced.", refresh_live=True, exact_flag=exact_flag)
        if name == "app_refresh_pool":
            acc_id = str(args.get("account_id") or "").strip() or None
            base = build_snapshot(data_dir=self.data_dir, home_dir=self.home_dir, period=period, include_external_harnesses=ext_flag, exact_only=exact_flag, project_filter=proj_arg)
            pool = load_pool(self.data_dir, home_dir=self.home_dir)
            if acc_id and not any(a["id"] == acc_id for a in pool["accounts"]):
                raise ValueError(f"Unknown account: {acc_id}")
            pool = refresh_pool_quotas(self.data_dir, pool, get_secret, usage_snap=base, account_id=acc_id, home_dir=self.home_dir)
            save_pool(self.data_dir, pool)
            return self._snapshot_result(period, ext_flag, proj_arg, text="Pool quotas refreshed.", exact_flag=exact_flag)
        if name == "app_upsert_account":
            before_ids = {a["id"] for a in load_pool(self.data_dir, home_dir=self.home_dir)["accounts"]}
            payload = {k: v for k, v in args.items() if k not in ("period", "include_external_harnesses", "exact_only", "project")}
            pool = upsert_account(self.data_dir, payload, home_dir=self.home_dir)
            new_ids = [a["id"] for a in pool["accounts"] if a["id"] not in before_ids]
            target_id = new_ids[0] if new_ids else re.sub(r"[^a-z0-9_-]+", "-", str(payload.get("id") or "").strip().lower()).strip("-_")[:48]
            if target_id:
                base = build_snapshot(data_dir=self.data_dir, home_dir=self.home_dir, period=period, include_external_harnesses=ext_flag, exact_only=exact_flag, project_filter=proj_arg)
                pool = refresh_pool_quotas(self.data_dir, pool, get_secret, usage_snap=base, account_id=target_id, home_dir=self.home_dir)
                save_pool(self.data_dir, pool)
            return self._snapshot_result(period, ext_flag, proj_arg, text=f"Saved account {target_id}.", exact_flag=exact_flag)
        if name == "app_delete_account":
            acc_id = str(args.get("account_id") or "").strip()
            if not acc_id:
                raise ValueError("account_id is required")
            delete_account(self.data_dir, acc_id)
            return self._snapshot_result(period, ext_flag, proj_arg, text=f"Deleted account {acc_id}.", exact_flag=exact_flag)
        if name == "app_pin_account":
            acc_id = str(args.get("account_id") or "").strip()
            rm = args.get("routing_mode")
            pin_account(self.data_dir, acc_id, routing_mode=(rm if isinstance(rm, str) and rm else None), home_dir=self.home_dir)
            return self._snapshot_result(period, ext_flag, proj_arg, text=f"Pinned account {acc_id}.", exact_flag=exact_flag)
        if name == "app_set_pool_prefs":
            rm = args.get("routing_mode") if isinstance(args.get("routing_mode"), str) else None
            lang = args.get("ui_lang") if isinstance(args.get("ui_lang"), str) else None
            set_pool_prefs(self.data_dir, routing_mode=rm, ui_lang=lang)
            return self._snapshot_result(period, ext_flag, proj_arg, text="Pool preferences updated.", exact_flag=exact_flag)
        if name == "app_rebuild_all_time":
            build_all_time_report(data_dir=self.data_dir, home_dir=self.home_dir, include_external=True if ext_flag is None else ext_flag, exact_only=bool(exact_flag) if exact_flag is not None else False, rebuild=True)
            return self._snapshot_result(period, ext_flag, proj_arg, text="All-time cache rebuilt.", exact_flag=exact_flag)
        raise KeyError(f"Unknown tool: {name}")

    def handle_request(self, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if req_id is None:
            return None
        try:
            if method == "initialize":
                result: Dict[str, Any] = {
                    "protocolVersion": str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION),
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
                    "serverInfo": {"name": "agy-usage", "version": "1.0.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": _tool_definitions()}
            elif method == "tools/call":
                tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                result = self.handle_tool_call(str(params.get("name") or ""), tool_args)
            elif method == "resources/list":
                result = {"resources": [{"uri": APP_URI, "name": "Usage & Quota Dashboard", "description": "Interactive token, USD/VND cost, and account pool dashboard", "mimeType": UI_MIME_TYPE}]}
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri != APP_URI:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"}}
                result = {"contents": [{"uri": APP_URI, "mimeType": UI_MIME_TYPE, "text": _assemble_ui_html(), "_meta": {"ui": {"prefersBorder": False}}}]}
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except KeyError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}
        except Exception as exc:
            print(f"[agy-usage] internal error on {method}: {exc}", file=sys.stderr, flush=True)
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}


def run_stdio_loop(data_dir: Path, home_dir: Optional[Path] = None) -> int:
    server = UsageMcpServer(data_dir=data_dir, home_dir=home_dir)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}, separators=(",", ":")) + "\n")
            sys.stdout.flush()
            continue
        resp = server.handle_request(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Antigravity usage, cost, quota & account pool MCP server.")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-usage")
    parser.add_argument("--home-dir", type=Path, default=None, help="Override user home for testing")
    parser.add_argument("--cli", action="store_true", help="Print snapshot in CLI mode and exit")
    parser.add_argument("--web", action="store_true", help="Launch standalone localhost web UI & proxy gateway")
    parser.add_argument("--port", type=int, default=8787, help="Port for --web server (default: 8787)")
    parser.add_argument("--period", choices=["week", "today", "30d", "all"], default="week")
    parser.add_argument("--all-harnesses", action="store_true", help="Include Claude Code & Codex logs")
    parser.add_argument("--exact-only", action="store_true", help="Exclude estimated IDE/archive totals")
    parser.add_argument("--project", default=None, help="Optional project slug/name filter")
    parser.add_argument("--json", action="store_true", help="Print raw JSON in CLI mode")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    data_dir = args.data_dir.expanduser()
    home_dir = args.home_dir.expanduser() if args.home_dir else None
    if args.cli:
        snap = build_snapshot(data_dir=data_dir, home_dir=home_dir, period=args.period, include_external_harnesses=True if args.all_harnesses else None, exact_only=True if args.exact_only else None, project_filter=args.project)
        print(json.dumps(snap, indent=2) if args.json else _format_summary_text(snap))
        return 0
    load_settings(data_dir)
    if args.web:
        server = UsageMcpServer(data_dir=data_dir, home_dir=home_dir)
        ctx = {"data_dir": data_dir, "load_pool": lambda d: load_pool(d, home_dir=home_dir), "save_pool": save_pool, "get_secret": get_secret}
        print(f"[agy-usage] web gateway listening on http://127.0.0.1:{args.port}", file=sys.stderr, flush=True)
        run_web_server("127.0.0.1", args.port, server.handle_tool_call, _assemble_ui_html, ctx)
        return 0
    return run_stdio_loop(data_dir=data_dir, home_dir=home_dir)


if __name__ == "__main__":
    raise SystemExit(main())
