"""Standalone all-time token, USD/VND cost, project, and model collector CLI."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from attribution import ProjectRef, load_all_antigravity_indexes, normalize_project_list  # noqa: E402
from parsers import load_records_cached  # noqa: E402
from pricing import load_settings  # noqa: E402
from scanner import ANTIGRAVITY_HARNESSES, _bucket_cost, _bucket_tokens, _get_tz  # noqa: E402


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _fmt_date(ts: float, tz: Any) -> str:
    return datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%d") if ts > 0 else "n/a"


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def build_all_time_report(
    *, data_dir: Path, home_dir: Optional[Path] = None, include_external: bool = True, exact_only: bool = False, rebuild: bool = False,
) -> Dict[str, Any]:
    """Scan all transcripts and archives across enabled harnesses and aggregate all-time usage."""
    home = (home_dir or Path.home()).expanduser()
    if rebuild:
        for cname in ("scan_cache_v3.json", "scan_cache_v2.json"):
            cache_file = data_dir / cname
            if cache_file.is_file():
                cache_file.unlink()

    settings = load_settings(data_dir)
    vnd_rate = int(settings.get("vnd_per_usd") or 25500)
    rate_overrides = settings.get("rate_overrides") or {}
    tz = _get_tz(str(settings.get("timezone") or "Asia/Ho_Chi_Minh"))

    db_index = load_all_antigravity_indexes(home)
    records = load_records_cached(data_dir=data_dir, home=home, include_external=include_external, exact_only=exact_only, db_index=db_index)

    grand = {"tokens": 0, "uncached_input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0, "conversations": 0}
    precision_stats: Dict[str, Any] = {
        "exact_tokens": 0, "exact_cost_usd": 0.0, "exact_conversations": 0,
        "estimated_tokens": 0, "estimated_cost_usd": 0.0, "estimated_conversations": 0,
    }
    by_harness: Dict[str, Dict[str, Any]] = {}
    monthly_raw: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"tokens": 0, "cost_usd": 0.0})
    by_project: Dict[str, Dict[str, Any]] = {}
    by_model: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"model": "", "tier": "", "tokens": 0, "cost_usd": 0.0, "steps": 0})

    for rec in records:
        harness, conv_id = str(rec["harness"]), str(rec["conv_id"])
        precision = "exact" if rec.get("precision", "exact") == "exact" else "estimated"
        db_info = db_index.get(conv_id, {}) if harness in ANTIGRAVITY_HARNESSES else {}
        raw_paths = list(db_info.get("uris") or db_info.get("resolved_uris") or rec.get("raw_paths") or [])
        if conv_id.startswith("claude:archive:") and not raw_paths:
            projects = [ProjectRef(slug="claude-historical-archive", name="Claude Historical Archive", path="~/.claude/stats-cache.json")]
        else:
            projects = normalize_project_list(raw_paths, home_dir=home)

        c_tok = c_in = c_cr = c_cw = c_out = 0
        c_cost = 0.0
        c_min_ts = float(rec.get("first_ts") or 0.0)
        c_max_ts = float(rec.get("last_ts") or 0.0)

        for b in rec.get("buckets") or []:
            tier, bcost = _bucket_cost(b, rate_overrides)
            btok = _bucket_tokens(b)
            bts = float(b.get("hour_ts") or 0.0)
            b_in, b_cr = int(b.get("uncached_input") or 0), int(b.get("cache_read") or 0)
            b_cw = int(b.get("cache_write_5m") or 0) + int(b.get("cache_write_1h") or 0)
            b_out, b_steps = int(b.get("output") or 0), int(b.get("steps") or 1)
            c_tok += btok
            c_in += b_in
            c_cr += b_cr
            c_cw += b_cw
            c_out += b_out
            c_cost += bcost
            if bts > 0:
                c_min_ts = bts if c_min_ts <= 0 or bts < c_min_ts else c_min_ts
                c_max_ts = bts if bts > c_max_ts else c_max_ts
                mkey = datetime.fromtimestamp(bts, tz=tz).strftime("%Y-%m")
            else:
                mkey = "unknown"
            monthly_raw[mkey]["tokens"] += btok
            monthly_raw[mkey]["cost_usd"] += bcost
            mname = str(b.get("model") or "unknown")
            me = by_model[mname]
            me["model"], me["tier"] = mname, tier
            me["tokens"] += btok
            me["cost_usd"] += bcost
            me["steps"] += b_steps

        if c_tok == 0 and c_cost == 0.0:
            continue
        grand["tokens"] += c_tok
        grand["uncached_input"] += c_in
        grand["cache_read"] += c_cr
        grand["cache_write"] += c_cw
        grand["output"] += c_out
        grand["cost_usd"] += c_cost
        grand["conversations"] += 1
        p_key = "exact" if precision == "exact" else "estimated"
        precision_stats[f"{p_key}_tokens"] += c_tok
        precision_stats[f"{p_key}_cost_usd"] += c_cost
        precision_stats[f"{p_key}_conversations"] += 1

        he = by_harness.setdefault(harness, {"tokens": 0, "uncached_input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "cost_usd": 0.0, "conversations": 0, "earliest_ts": 0.0, "latest_ts": 0.0})
        he["tokens"] += c_tok
        he["uncached_input"] += c_in
        he["cache_read"] += c_cr
        he["cache_write"] += c_cw
        he["output"] += c_out
        he["cost_usd"] += c_cost
        he["conversations"] += 1
        if c_min_ts > 0 and (he["earliest_ts"] == 0.0 or c_min_ts < he["earliest_ts"]):
            he["earliest_ts"] = c_min_ts
        if c_max_ts > he["latest_ts"]:
            he["latest_ts"] = c_max_ts

        weight = 1.0 / len(projects)
        for pref in projects:
            pe = by_project.setdefault(pref.slug, {"slug": pref.slug, "name": pref.name, "path": pref.path, "tokens": 0.0, "cost_usd": 0.0, "conversations": 0, "harnesses": set()})
            pe["tokens"] += c_tok * weight
            pe["cost_usd"] += c_cost * weight
            pe["conversations"] += 1
            pe["harnesses"].add(harness)

    top_projects = sorted(
        ({"slug": p["slug"], "name": p["name"], "path": p["path"], "tokens": int(round(p["tokens"])), "cost_usd": round(p["cost_usd"], 4), "cost_vnd": round(p["cost_usd"] * vnd_rate), "conversations": p["conversations"], "harnesses": sorted(p["harnesses"])} for p in by_project.values()),
        key=lambda x: x["cost_usd"], reverse=True,
    )[:25]
    top_models = sorted(
        ({"model": m["model"], "tier": m["tier"], "tokens": m["tokens"], "cost_usd": round(m["cost_usd"], 4), "cost_vnd": round(m["cost_usd"] * vnd_rate), "steps": m["steps"]} for m in by_model.values()),
        key=lambda x: x["cost_usd"], reverse=True,
    )[:20]
    monthly_series = {k: {"tokens": v["tokens"], "cost_usd": round(v["cost_usd"], 4), "cost_vnd": round(v["cost_usd"] * vnd_rate)} for k, v in sorted(monthly_raw.items())}
    harness_out = {
        k: {**v, "cost_usd": round(v["cost_usd"], 4), "cost_vnd": round(v["cost_usd"] * vnd_rate)}
        for k, v in sorted(by_harness.items(), key=lambda kv: kv[1]["cost_usd"], reverse=True)
    }

    report = {
        "generated_at": time.time(),
        "exact_only": exact_only,
        "grand_totals": {**grand, "cost_usd": round(grand["cost_usd"], 4), "cost_vnd": round(grand["cost_usd"] * vnd_rate)},
        "precision": {
            **precision_stats,
            "exact_cost_usd": round(precision_stats["exact_cost_usd"], 4),
            "estimated_cost_usd": round(precision_stats["estimated_cost_usd"], 4),
        },
        "by_harness": harness_out,
        "monthly_series": monthly_series,
        "top_projects": top_projects,
        "top_models": top_models,
        "_tz_name": str(settings.get("timezone") or "Asia/Ho_Chi_Minh"),
    }
    _atomic_write_text(data_dir / "all_time_report.json", json.dumps({k: v for k, v in report.items() if k != "_tz_name"}, indent=2) + "\n")
    return report


def _write_csv(csv_path: Path, report: Dict[str, Any]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["section", "key", "name", "tokens", "uncached_input", "cache_read", "cache_write", "output", "cost_usd", "cost_vnd", "count"])
        gt = report["grand_totals"]
        w.writerow(["grand_total", "all", "Grand Total", gt["tokens"], gt["uncached_input"], gt["cache_read"], gt["cache_write"], gt["output"], gt["cost_usd"], gt["cost_vnd"], gt["conversations"]])
        for h, d in report["by_harness"].items():
            w.writerow(["harness", h, h, d["tokens"], d["uncached_input"], d["cache_read"], d["cache_write"], d["output"], d["cost_usd"], d["cost_vnd"], d["conversations"]])
        for mk, d in report["monthly_series"].items():
            w.writerow(["month", mk, mk, d["tokens"], "", "", "", "", d["cost_usd"], d["cost_vnd"], ""])
        for p in report["top_projects"]:
            w.writerow(["project", p["slug"], p["name"], p["tokens"], "", "", "", "", p["cost_usd"], p["cost_vnd"], p["conversations"]])
        for m in report["top_models"]:
            w.writerow(["model", m["model"], m["tier"], m["tokens"], "", "", "", "", m["cost_usd"], m["cost_vnd"], m["steps"]])


def format_report_text(report: Dict[str, Any]) -> str:
    """Format all-time report as concise terminal tables."""
    gt = report["grand_totals"]
    pr = report.get("precision") or {}
    tz = _get_tz(str(report.get("_tz_name") or "Asia/Ho_Chi_Minh"))
    lines = [
        "=== ALL-TIME AI USAGE REPORT ===",
        f"Grand Total: {_fmt_tok(gt['tokens'])} tokens | ${gt['cost_usd']:,.2f} (~{gt['cost_vnd']:,} VND) | {gt['conversations']} convs",
        f"  Breakdown: in={_fmt_tok(gt['uncached_input'])} | cache_read={_fmt_tok(gt['cache_read'])} | cache_write={_fmt_tok(gt['cache_write'])} | out={_fmt_tok(gt['output'])}",
    ]
    if pr:
        lines.append(
            f"  Exact vs Estimated: exact={_fmt_tok(int(pr.get('exact_tokens') or 0))} (${float(pr.get('exact_cost_usd') or 0):,.2f}, {int(pr.get('exact_conversations') or 0)} convs) | "
            f"estimated={_fmt_tok(int(pr.get('estimated_tokens') or 0))} (${float(pr.get('estimated_cost_usd') or 0):,.2f}, {int(pr.get('estimated_conversations') or 0)} convs)"
        )
    lines.extend(["", "Per-Harness Breakdown:", f"  {'Harness':15s} {'Tokens':>10s} {'Cost USD':>12s} {'Convs':>7s} {'Span':>23s}"])
    for h, d in report["by_harness"].items():
        span = f"{_fmt_date(d['earliest_ts'], tz)}..{_fmt_date(d['latest_ts'], tz)}"
        lines.append(f"  {h:15s} {_fmt_tok(d['tokens']):>10s} ${d['cost_usd']:>11,.2f} {d['conversations']:>7d} {span:>23s}")
    lines.extend(["", "Monthly Breakdown:"])
    for mk, d in report["monthly_series"].items():
        lines.append(f"  {mk:8s} {_fmt_tok(d['tokens']):>10s} tokens | ${d['cost_usd']:>10,.2f} | {d['cost_vnd']:>14,} VND")
    lines.extend(["", "Top 20 Projects:"])
    for i, p in enumerate(report["top_projects"][:20], 1):
        lines.append(f"  {i:2d}. {p['name'][:30]:30s} {_fmt_tok(p['tokens']):>9s} | ${p['cost_usd']:>9,.2f} | {p['conversations']:>4d} convs | {','.join(p['harnesses'])}")
    lines.extend(["", "Top 15 Models:"])
    for i, m in enumerate(report["top_models"][:15], 1):
        lines.append(f"  {i:2d}. {m['model'][:34]:34s} {_fmt_tok(m['tokens']):>9s} | ${m['cost_usd']:>9,.2f} | {m['steps']:>6d} steps")
    return "\n".join(lines)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Collect all-time usage & cost report across Antigravity, Claude Code, and Codex.")
    p.add_argument("--data-dir", type=Path, default=Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-usage")
    p.add_argument("--home-dir", type=Path, default=None, help="Override user home directory")
    p.add_argument("--antigravity-only", action="store_true", help="Exclude Claude Code and Codex logs/archives")
    p.add_argument("--all-harnesses", action="store_true", help="Include all harnesses (default unless --antigravity-only)")
    p.add_argument("--exact-only", action="store_true", help="Exclude estimated IDE/archive totals (exact logged tokens only)")
    p.add_argument("--rebuild", action="store_true", help="Force clean rescan by deleting scan_cache_v3.json")
    p.add_argument("--json", action="store_true", help="Print JSON report to stdout")
    p.add_argument("--export", type=Path, default=None, help="Export JSON report to target file")
    p.add_argument("--csv", type=Path, default=None, help="Export CSV breakdown to target file")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    data_dir = args.data_dir.expanduser()
    home_dir = args.home_dir.expanduser() if args.home_dir else None
    include_external = False if args.antigravity_only else True
    report = build_all_time_report(data_dir=data_dir, home_dir=home_dir, include_external=include_external, exact_only=args.exact_only, rebuild=args.rebuild)
    clean_report = {k: v for k, v in report.items() if k != "_tz_name"}
    if args.export:
        _atomic_write_text(args.export.expanduser(), json.dumps(clean_report, indent=2) + "\n")
    if args.csv:
        _write_csv(args.csv.expanduser(), clean_report)
    print(json.dumps(clean_report, indent=2) if args.json else format_report_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
