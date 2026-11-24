"""Usage, cost, project attribution, and weekly quota aggregator."""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from attribution import ProjectRef, load_all_antigravity_indexes, normalize_project_list
from parsers import load_records_cached
from pricing import compute_step_cost, effective_rate_table, load_settings

ANTIGRAVITY_HARNESSES = {"antigravity", "antigravity-app", "antigravity-ide", "antigravity-cli"}


def _get_tz(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, Exception):
        return ZoneInfo("UTC")


def compute_window_bounds(
    settings: Dict[str, Any],
    now_ts: Optional[float] = None,
) -> Dict[str, float]:
    """Compute epoch bounds for rolling/fixed week, 5h sprint, today, and 30d."""
    now = now_ts if now_ts is not None else time.time()
    tz = _get_tz(str(settings.get("timezone") or "Asia/Ho_Chi_Minh"))
    now_dt = datetime.fromtimestamp(now, tz=tz)
    today_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    if settings.get("window_mode") == "fixed_week":
        target_wd = int(settings.get("reset_weekday", 0)) % 7
        target_hr = int(settings.get("reset_hour", 0)) % 24
        anchor = now_dt.replace(hour=target_hr, minute=0, second=0, microsecond=0)
        days_back = (now_dt.weekday() - target_wd) % 7
        candidate = anchor - timedelta(days=days_back)
        if candidate > now_dt:
            candidate -= timedelta(days=7)
        week_start = candidate.timestamp()
        week_end = (candidate + timedelta(days=7)).timestamp()
    else:
        week_start = now - (7 * 86400)
        week_end = now

    return {
        "now": now,
        "week_start": week_start,
        "week_end": week_end,
        "sprint_5h_start": now - (5 * 3600),
        "today_start": today_start,
        "30d_start": now - (30 * 86400),
    }


def _bucket_cost(b: Dict[str, Any], rate_overrides: Dict[str, Any]) -> Tuple[str, float]:
    return compute_step_cost(
        model_id=str(b["model"]),
        uncached_input=int(b["uncached_input"]),
        cache_read=int(b["cache_read"]),
        cache_write_5m=int(b.get("cache_write_5m", 0)),
        cache_write_1h=int(b.get("cache_write_1h", 0)),
        output=int(b["output"]),
        legacy_total=int(b.get("legacy_total", 0)),
        force_high_ctx=bool(int(b.get("high_ctx", 0)) == 1),
        rate_overrides=rate_overrides,
    )


def _bucket_tokens(b: Dict[str, Any]) -> int:
    leg = int(b.get("legacy_total", 0))
    if leg > 0 and int(b["uncached_input"]) == 0 and int(b["output"]) == 0:
        return leg
    return (
        int(b["uncached_input"])
        + int(b["cache_read"])
        + int(b.get("cache_write_5m", 0))
        + int(b.get("cache_write_1h", 0))
        + int(b["output"])
    )


def build_snapshot(
    *,
    data_dir: Path,
    home_dir: Optional[Path] = None,
    period: str = "week",
    include_external_harnesses: Optional[bool] = None,
    exact_only: Optional[bool] = None,
    project_filter: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Scan transcripts incrementally and build complete dashboard/CLI payload."""
    home = home_dir or Path.home()
    settings = load_settings(data_dir)
    include_external = (
        bool(settings.get("include_external_harnesses", False))
        if include_external_harnesses is None
        else bool(include_external_harnesses)
    )
    exact_only_val = bool(settings.get("exact_only", False)) if exact_only is None else bool(exact_only)

    bounds = compute_window_bounds(settings, now_ts=now_ts)
    now = bounds["now"]
    period_key = period if period in ("week", "today", "30d", "all") else "week"
    period_start = {
        "week": bounds["week_start"],
        "today": bounds["today_start"],
        "30d": bounds["30d_start"],
        "all": 0.0,
    }[period_key]

    db_index = load_all_antigravity_indexes(home)
    records = load_records_cached(
        data_dir=data_dir,
        home=home,
        include_external=include_external,
        exact_only=exact_only_val,
        db_index=db_index,
    )

    rate_overrides = settings.get("rate_overrides") or {}
    tz = _get_tz(str(settings.get("timezone") or "Asia/Ho_Chi_Minh"))

    today_dt = datetime.fromtimestamp(now, tz=tz).date()
    daily_map: Dict[str, Dict[str, Any]] = {
        (today_dt - timedelta(days=i)).isoformat(): {
            "date": (today_dt - timedelta(days=i)).isoformat(),
            "cost_usd": 0.0,
            "total_tokens": 0,
            "uncached_input": 0,
            "cache_read": 0,
            "output": 0,
        }
        for i in range(13, -1, -1)
    }
    monthly_map: Dict[str, Dict[str, Any]] = {}

    agy_week_usd = 0.0
    agy_week_tokens = 0
    agy_5h_usd = 0.0
    agy_5h_tokens = 0

    period_totals = {
        "cost_usd": 0.0,
        "total_tokens": 0,
        "uncached_input": 0,
        "cache_read": 0,
        "cache_write": 0,
        "output": 0,
        "conversations": 0,
        "steps": 0,
    }
    precision_stats: Dict[str, Any] = {
        "exact_tokens": 0, "exact_cost_usd": 0.0, "exact_conversations": 0,
        "estimated_tokens": 0, "estimated_cost_usd": 0.0, "estimated_conversations": 0,
    }
    by_harness: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"cost_usd": 0.0, "total_tokens": 0, "conversations": 0})
    by_model: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"model": "", "tier": "", "cost_usd": 0.0, "total_tokens": 0, "uncached_input": 0, "cache_read": 0, "output": 0, "steps": 0}
    )
    by_project: Dict[str, Dict[str, Any]] = {}

    q_filter = (project_filter or "").strip().lower()

    for rec in records:
        harness = rec["harness"]
        conv_id = rec["conv_id"]
        precision = "exact" if rec.get("precision", "exact") == "exact" else "estimated"
        db_info = db_index.get(conv_id, {}) if harness in ANTIGRAVITY_HARNESSES else {}
        title = str(db_info.get("title") or rec.get("title") or conv_id[:12])
        raw_paths = list(db_info.get("uris") or db_info.get("resolved_uris") or rec.get("raw_paths") or [])
        projects: List[ProjectRef] = normalize_project_list(raw_paths, home_dir=home)

        # Always measure global Antigravity weekly & 5h quota from exact telemetry only
        parsed_buckets: List[Tuple[Dict[str, Any], str, float, int]] = []
        for b in rec.get("buckets", []):
            bts = float(b["hour_ts"])
            tier, bcost = _bucket_cost(b, rate_overrides)
            btok = _bucket_tokens(b)
            if harness in ANTIGRAVITY_HARNESSES and precision == "exact":
                if bts >= bounds["week_start"]:
                    agy_week_usd += bcost
                    agy_week_tokens += btok
                if bts >= bounds["sprint_5h_start"]:
                    agy_5h_usd += bcost
                    agy_5h_tokens += btok
            parsed_buckets.append((b, tier, bcost, btok))

        if q_filter and not any(q_filter in p.slug or q_filter in p.name.lower() for p in projects):
            continue

        weight = 1.0 / len(projects)
        conv_cost = 0.0
        conv_tokens = 0
        conv_uncached = 0
        conv_cache_read = 0
        conv_cache_write = 0
        conv_output = 0
        conv_steps = 0
        conv_last_ts = float(rec.get("last_ts") or 0.0)
        conv_models: Dict[str, int] = defaultdict(int)

        for b, tier, bcost, btok in parsed_buckets:
            bts = float(b["hour_ts"])
            day_str = datetime.fromtimestamp(bts, tz=tz).date().isoformat()
            if bts > 0:
                m_entry = monthly_map.setdefault(
                    day_str[:7],
                    {"date": day_str[:7], "cost_usd": 0.0, "total_tokens": 0, "uncached_input": 0, "cache_read": 0, "output": 0},
                )
                m_entry["cost_usd"] += bcost
                m_entry["total_tokens"] += btok
                m_entry["uncached_input"] += int(b["uncached_input"])
                m_entry["cache_read"] += int(b["cache_read"])
                m_entry["output"] += int(b["output"])
            if day_str in daily_map:
                d_entry = daily_map[day_str]
                d_entry["cost_usd"] += bcost
                d_entry["total_tokens"] += btok
                d_entry["uncached_input"] += int(b["uncached_input"])
                d_entry["cache_read"] += int(b["cache_read"])
                d_entry["output"] += int(b["output"])

            if bts < period_start:
                continue

            conv_cost += bcost
            conv_tokens += btok
            conv_uncached += int(b["uncached_input"])
            conv_cache_read += int(b["cache_read"])
            conv_cache_write += int(b.get("cache_write_5m", 0)) + int(b.get("cache_write_1h", 0))
            conv_output += int(b["output"])
            conv_steps += int(b.get("steps", 1))
            mname = str(b["model"])
            conv_models[mname] += btok

            m_entry = by_model[mname]
            m_entry["model"] = mname
            m_entry["tier"] = tier
            m_entry["cost_usd"] += bcost
            m_entry["total_tokens"] += btok
            m_entry["uncached_input"] += int(b["uncached_input"])
            m_entry["cache_read"] += int(b["cache_read"])
            m_entry["output"] += int(b["output"])
            m_entry["steps"] += int(b.get("steps", 1))

        if conv_tokens == 0 and conv_cost == 0.0:
            continue

        period_totals["cost_usd"] += conv_cost
        period_totals["total_tokens"] += conv_tokens
        period_totals["uncached_input"] += conv_uncached
        period_totals["cache_read"] += conv_cache_read
        period_totals["cache_write"] += conv_cache_write
        period_totals["output"] += conv_output
        period_totals["conversations"] += 1
        period_totals["steps"] += conv_steps
        p_key = "exact" if precision == "exact" else "estimated"
        precision_stats[f"{p_key}_tokens"] += conv_tokens
        precision_stats[f"{p_key}_cost_usd"] += conv_cost
        precision_stats[f"{p_key}_conversations"] += 1

        h_entry = by_harness[harness]
        h_entry["cost_usd"] += conv_cost
        h_entry["total_tokens"] += conv_tokens
        h_entry["conversations"] += 1

        top_model = max(conv_models.items(), key=lambda kv: kv[1])[0] if conv_models else ""
        for pref in projects:
            p_entry = by_project.get(pref.slug)
            if p_entry is None:
                p_entry = {
                    "slug": pref.slug,
                    "name": pref.name,
                    "path": pref.path,
                    "cost_usd": 0.0,
                    "total_tokens": 0.0,
                    "uncached_input": 0.0,
                    "cache_read": 0.0,
                    "output": 0.0,
                    "conversations": 0,
                    "harnesses": set(),
                    "last_ts": 0.0,
                    "recent_conversations": [],
                }
                by_project[pref.slug] = p_entry
            p_entry["cost_usd"] += conv_cost * weight
            p_entry["total_tokens"] += conv_tokens * weight
            p_entry["uncached_input"] += conv_uncached * weight
            p_entry["cache_read"] += conv_cache_read * weight
            p_entry["output"] += conv_output * weight
            p_entry["conversations"] += 1
            p_entry["harnesses"].add(harness)
            p_entry["last_ts"] = max(p_entry["last_ts"], conv_last_ts)
            p_entry["recent_conversations"].append({
                "id": conv_id,
                "title": title,
                "harness": harness,
                "top_model": top_model,
                "share": round(weight, 3),
                "cost_usd": round(conv_cost * weight, 4),
                "total_tokens": int(round(conv_tokens * weight)),
                "last_ts": conv_last_ts,
            })

    project_list = sorted(
        (
            {
                "slug": p["slug"],
                "name": p["name"],
                "path": p["path"],
                "cost_usd": round(p["cost_usd"], 4),
                "total_tokens": int(round(p["total_tokens"])),
                "uncached_input": int(round(p["uncached_input"])),
                "cache_read": int(round(p["cache_read"])),
                "output": int(round(p["output"])),
                "conversations": p["conversations"],
                "harnesses": sorted(p["harnesses"]),
                "last_ts": p["last_ts"],
                "recent_conversations": sorted(p["recent_conversations"], key=lambda c: c["cost_usd"], reverse=True)[:8],
            }
            for p in by_project.values()
        ),
        key=lambda p: p["cost_usd"],
        reverse=True,
    )

    models_list = sorted(
        ({**m, "cost_usd": round(m["cost_usd"], 4)} for m in by_model.values()),
        key=lambda m: m["cost_usd"],
        reverse=True,
    )

    weekly_cap = float(settings["weekly_cap_usd"])
    sprint_cap = float(settings["sprint_5h_cap_usd"])
    elapsed_days = max(0.05, (now - bounds["week_start"]) / 86400.0)
    burn_daily = agy_week_usd / elapsed_days
    projected_weekly_usd = burn_daily * 7.0

    return {
        "generated_at": now,
        "period": period_key,
        "include_external_harnesses": include_external,
        "exact_only": exact_only_val,
        "project_filter": project_filter or "",
        "settings": settings,
        "rate_table": effective_rate_table(rate_overrides),
        "quota": {
            "window_mode": settings["window_mode"],
            "week_start_ts": bounds["week_start"],
            "week_end_ts": bounds["week_end"],
            "weekly_cap_usd": round(weekly_cap, 2),
            "weekly_spent_usd": round(agy_week_usd, 4),
            "weekly_tokens": agy_week_tokens,
            "weekly_remaining_usd": round(max(0.0, weekly_cap - agy_week_usd), 4),
            "weekly_pct": round((agy_week_usd / weekly_cap) * 100.0, 1) if weekly_cap > 0 else 0.0,
            "burn_rate_daily_usd": round(burn_daily, 4),
            "projected_weekly_usd": round(projected_weekly_usd, 2),
            "projected_weekly_pct": round((projected_weekly_usd / weekly_cap) * 100.0, 1) if weekly_cap > 0 else 0.0,
            "sprint_5h_cap_usd": round(sprint_cap, 2),
            "sprint_5h_spent_usd": round(agy_5h_usd, 4),
            "sprint_5h_tokens": agy_5h_tokens,
            "sprint_5h_pct": round((agy_5h_usd / sprint_cap) * 100.0, 1) if sprint_cap > 0 else 0.0,
            "calibration": settings.get("calibration"),
        },
        "totals": {**period_totals, "cost_usd": round(period_totals["cost_usd"], 4)},
        "precision": {
            **precision_stats,
            "exact_cost_usd": round(precision_stats["exact_cost_usd"], 4),
            "estimated_cost_usd": round(precision_stats["estimated_cost_usd"], 4),
        },
        "by_harness": {k: {**v, "cost_usd": round(v["cost_usd"], 4)} for k, v in by_harness.items()},
        "projects": project_list[:60],
        "models": models_list,
        "daily_series": [{**d, "cost_usd": round(d["cost_usd"], 4)} for d in daily_map.values()],
        "monthly_series": [{**monthly_map[k], "cost_usd": round(monthly_map[k]["cost_usd"], 4)} for k in sorted(monthly_map)],
    }
