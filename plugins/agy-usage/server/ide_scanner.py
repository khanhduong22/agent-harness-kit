"""Token estimator for zero-token Antigravity IDE/CLI transcripts and pruned DB rows."""

from __future__ import annotations

import json
import re
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from attribution import extract_workspace_hints_from_text

ANTIGRAVITY_SURFACES: Tuple[Tuple[str, str], ...] = (
    ("antigravity", "antigravity-app"),
    ("antigravity-ide", "antigravity-ide"),
    ("antigravity-cli", "antigravity-cli"),
)
MODEL_SEL_RE = re.compile(
    r"changed setting `Model Selection` from .*? to ([A-Za-z0-9][A-Za-z0-9 .()-]+?)(?=\.(?:\s|$)|\\n|\n|<|$)"
)
IDE_CUTOFF_TS = 1791417600.0  # 2026-10-08T00:00:00Z
FALLBACK_STEP_RATES = (2153, 39081, 290)


def parse_iso_ts(val: Any) -> Optional[float]:
    """Parse an ISO-8601 timestamp string to UTC epoch seconds."""
    if not isinstance(val, str) or not val:
        return None
    try:
        s = val.strip()
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()
    except Exception:
        return None


def _parse_valid_db_ts(val: Any) -> Optional[float]:
    """Parse DB `last_modified_time`, rejecting sentinel years < 2020 (e.g. `0001-01-01`)."""
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        s = val.strip()
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        if dt.year < 2020:
            return None
        return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()
    except Exception:
        return None


def normalize_agy_model(raw: str, *, alias_v4: bool = False) -> str:
    """Normalize an Antigravity `Model Selection` display name into a model slug."""
    low = raw.strip().lower()
    if low.startswith("orchestrator"):
        inner = re.sub(r"^orchestrator\s*", "", low).strip(" ()")
        return "gemini-pro-orchestrator" if not inner or inner == "carbon" else "gemini-pro-orchestrator-" + re.sub(r"[^a-z0-9]+", "-", inner).strip("-")
    slug = re.sub(r"[^a-z0-9]+", "-", low).strip("-") if "claude" in low else re.sub(r"[^a-z0-9.]+", "-", low).strip("-.")
    if slug == "gemini-3":
        return "gemini-3-pro"
    if alias_v4 and slug == "claude-opus-4":
        return "claude-opus-4-6"
    if alias_v4 and slug == "claude-sonnet-4":
        return "claude-sonnet-4-6"
    return slug or "gemini-pro-default"


def add_bucket(
    buckets: Dict[Tuple[int, str, int], Dict[str, Any]], ts: float, model: str,
    uncached: int = 0, cache_read: int = 0, cw5: int = 0, cw1: int = 0, output: int = 0, legacy_total: int = 0, high_ctx: int = 0,
) -> None:
    """Accumulate token counters into an hourly `(hour_ts, model, high_ctx)` bucket."""
    hour_ts = int(ts // 3600) * 3600
    entry = buckets.setdefault(
        (hour_ts, model, high_ctx),
        {"hour_ts": hour_ts, "model": model, "high_ctx": high_ctx, "steps": 0, "uncached_input": 0, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0, "output": 0, "legacy_total": 0},
    )
    entry["steps"] += 1
    for k, v in (("uncached_input", uncached), ("cache_read", cache_read), ("cache_write_5m", cw5), ("cache_write_1h", cw1), ("output", output), ("legacy_total", legacy_total)):
        entry[k] += max(0, v)


def estimate_transcript_file(fp: Path, home_dir: Path, harness: str) -> Dict[str, Any]:
    """Estimate token usage from a zero-telemetry JSONL (`transcript_full`, `transcript`, or `overview.txt`)."""
    conv_id = fp.parent.parent.parent.name
    buckets: Dict[Tuple[int, str, int], Dict[str, Any]] = {}
    hint_lines: List[str] = []
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    active_model = "gemini-pro-default"
    running_ctx = 12_000
    prev_ctx = 0
    try:
        fallback_mtime = fp.stat().st_mtime
    except OSError:
        fallback_mtime = 0.0

    with fp.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh):
            if idx < 60:
                hint_lines.append(line)
            try:
                parsed = json.loads(line)
                obj = parsed if isinstance(parsed, dict) else None
            except Exception:
                obj = None
            if "Model Selection" in line:
                text = obj["content"] if obj and isinstance(obj.get("content"), str) else line
                obj_type = str(obj.get("type") or "") if obj else ""
                if obj_type in ("", "USER_INPUT") or "<USER_SETTINGS_CHANGE>" in text:
                    m = MODEL_SEL_RE.search(text)
                    if m:
                        active_model = normalize_agy_model(m.group(1), alias_v4=True)
            if obj is None:
                continue
            ts = parse_iso_ts(obj.get("created_at"))
            if ts is not None:
                first_ts = ts if first_ts is None or ts < first_ts else first_ts
                last_ts = ts if last_ts is None or ts > last_ts else last_ts
            raw_model = str(obj.get("model") or "").strip()
            if raw_model:
                active_model = raw_model

            content = str(obj.get("content") or "")
            thinking = str(obj.get("thinking") or "")
            tc = obj.get("tool_calls")
            tc_str = json.dumps(tc, separators=(",", ":")) if isinstance(tc, (list, dict)) else str(tc or "")
            step_chars = len(content) + len(thinking) + len(tc_str)
            running_ctx = min(300_000, running_ctx + (step_chars // 4))

            if obj.get("type") == "PLANNER_RESPONSE":
                out_tok = max(64, step_chars // 4)
                if prev_ctx == 0:
                    uncached, cache_read = running_ctx, 0
                else:
                    cache_read, uncached = prev_ctx, max(128, running_ctx - prev_ctx)
                prev_ctx = running_ctx
                step_ts = ts if ts is not None else (last_ts if last_ts is not None else fallback_mtime)
                if step_ts > 0:
                    first_ts = step_ts if first_ts is None or step_ts < first_ts else first_ts
                    last_ts = step_ts if last_ts is None or step_ts > last_ts else last_ts
                    add_bucket(buckets, step_ts, raw_model or active_model, uncached=uncached, cache_read=cache_read, output=out_tok, high_ctx=1 if (uncached + cache_read) > 200_000 else 0)

    return {
        "harness": harness,
        "precision": "estimated",
        "conv_id": conv_id,
        "title": "",
        "raw_paths": extract_workspace_hints_from_text("\n".join(hint_lines), home_dir=home_dir),
        "first_ts": first_ts or 0.0,
        "last_ts": last_ts or 0.0,
        "buckets": list(buckets.values()),
    }


def _compute_empirical_step_rates(db_index: Dict[str, Dict[str, Any]], exact_records: List[Dict[str, Any]]) -> Tuple[int, int, int]:
    in_rates: List[float] = []
    cr_rates: List[float] = []
    out_rates: List[float] = []
    for rec in exact_records:
        cid = str(rec.get("conv_id") or "")
        sc = int((db_index.get(cid) or {}).get("step_count") or 0)
        if sc < 5:
            continue
        t_in = sum(int(b.get("uncached_input") or 0) for b in rec.get("buckets") or [])
        t_cr = sum(int(b.get("cache_read") or 0) for b in rec.get("buckets") or [])
        t_out = sum(int(b.get("output") or 0) for b in rec.get("buckets") or [])
        if t_in + t_cr + t_out <= 0:
            continue
        in_rates.append(t_in / sc)
        cr_rates.append(t_cr / sc)
        out_rates.append(t_out / sc)
    if len(in_rates) < 5:
        return FALLBACK_STEP_RATES
    return (
        max(1, int(round(statistics.median(in_rates)))),
        max(0, int(round(statistics.median(cr_rates)))),
        max(1, int(round(statistics.median(out_rates)))),
    )


def recover_pruned_antigravity_rows(
    db_index: Dict[str, Dict[str, Any]],
    seen_conv_ids: Set[str],
    exact_records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Recover pruned conversations present in `conversation_summaries.db` using empirical step medians."""
    in_step, cr_step, out_step = _compute_empirical_step_rates(db_index, exact_records)
    recovered: List[Dict[str, Any]] = []
    for cid, info in db_index.items():
        if cid in seen_conv_ids:
            continue
        step_count = int(info.get("step_count") or 0)
        if step_count <= 0:
            continue
        ts = _parse_valid_db_ts(info.get("last_modified_time"))
        if ts is None:
            continue
        source, origin = str(info.get("source") or ""), str(info.get("origin") or "")
        if "CLI" in source or origin == "antigravity-cli":
            surface = "antigravity-cli"
        elif origin == "antigravity-ide" or ts < IDE_CUTOFF_TS:
            surface = "antigravity-ide"
        else:
            surface = "antigravity-app"

        buckets: Dict[Tuple[int, str, int], Dict[str, Any]] = {}
        add_bucket(buckets, ts, "gemini-pro-default", uncached=step_count * in_step, cache_read=step_count * cr_step, output=step_count * out_step)
        for b in buckets.values():
            b["precision"] = "estimated"
        raw_paths = list(info.get("uris") or info.get("resolved_uris") or [])
        recovered.append({
            "harness": surface,
            "precision": "estimated",
            "conv_id": cid,
            "title": str(info.get("title") or ""),
            "raw_paths": raw_paths,
            "first_ts": ts,
            "last_ts": ts,
            "buckets": list(buckets.values()),
        })
    return recovered
