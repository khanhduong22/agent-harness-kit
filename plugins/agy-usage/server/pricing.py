"""Model rate resolution, step cost computation, and settings persistence."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_RATES: Dict[str, Dict[str, Any]] = {
    "claude_opus": {
        "label": "Claude Opus 4.6+",
        "input": 5.00,
        "cache_read": 0.50,
        "cache_write_5m": 6.25,
        "cache_write_1h": 10.00,
        "output": 25.00,
    },
    "claude_sonnet": {
        "label": "Claude Sonnet 4.6 / 5.x",
        "input": 3.00,
        "cache_read": 0.30,
        "cache_write_5m": 3.75,
        "cache_write_1h": 6.00,
        "output": 15.00,
    },
    "claude_haiku": {
        "label": "Claude Haiku",
        "input": 1.00,
        "cache_read": 0.10,
        "cache_write_5m": 1.25,
        "cache_write_1h": 2.00,
        "output": 5.00,
    },
    "gemini_pro_standard": {
        "label": "Gemini Pro / Orchestrator (<=200k)",
        "input": 2.00,
        "cache_read": 0.20,
        "cache_write_5m": 2.00,
        "cache_write_1h": 2.00,
        "output": 12.00,
    },
    "gemini_pro_high_ctx": {
        "label": "Gemini Pro / Orchestrator (>200k)",
        "input": 4.00,
        "cache_read": 0.40,
        "cache_write_5m": 4.00,
        "cache_write_1h": 4.00,
        "output": 18.00,
    },
    "gemini_flash": {
        "label": "Gemini Flash / Tiered",
        "input": 0.75,
        "cache_read": 0.075,
        "cache_write_5m": 0.75,
        "cache_write_1h": 0.75,
        "output": 3.75,
    },
    "gemini_flash_lite": {
        "label": "Gemini Flash-Lite",
        "input": 0.25,
        "cache_read": 0.025,
        "cache_write_5m": 0.25,
        "cache_write_1h": 0.25,
        "output": 1.50,
    },
    "openai_codex": {
        "label": "OpenAI GPT / Codex",
        "input": 1.25,
        "cache_read": 0.125,
        "cache_write_5m": 1.25,
        "cache_write_1h": 1.25,
        "output": 10.00,
    },
    "glm": {
        "label": "GLM-5 / Open Weights",
        "input": 0.50,
        "cache_read": 0.10,
        "cache_write_5m": 0.50,
        "cache_write_1h": 0.50,
        "output": 2.00,
    },
}

DEFAULT_SETTINGS: Dict[str, Any] = {
    "weekly_cap_usd": 50.0,
    "sprint_5h_cap_usd": 12.0,
    "window_mode": "rolling_7d",
    "reset_weekday": 0,
    "reset_hour": 0,
    "timezone": "Asia/Ho_Chi_Minh",
    "currency": "USD",
    "vnd_per_usd": 25500,
    "include_external_harnesses": False,
    "exact_only": False,
    "calibration": None,
    "rate_overrides": {},
}

RATE_NUMERIC_FIELDS = ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")


def resolve_tier(model_id: str, prompt_context_tokens: int = 0) -> str:
    """Map an Antigravity, Claude, or Codex model string to its pricing tier key."""
    m = (model_id or "").strip().lower()
    if "opus" in m:
        return "claude_opus"
    if "sonnet" in m:
        return "claude_sonnet"
    if "haiku" in m:
        return "claude_haiku"
    if "flash-lite" in m or "flash_lite" in m:
        return "gemini_flash_lite"
    if "flash" in m or "tiered" in m or "hydrogen-medium" in m or "hydrogen-low" in m:
        return "gemini_flash"
    if any(k in m for k in ("gpt", "codex", "o3", "o4")) or m in ("unknown", "codex-legacy"):
        return "openai_codex"
    if "glm" in m:
        return "glm"
    return "gemini_pro_high_ctx" if prompt_context_tokens > 200_000 else "gemini_pro_standard"


def resolve_model_rate(
    model_id: str,
    prompt_context_tokens: int = 0,
    rate_overrides: Optional[Dict[str, Any]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Return `(tier_key, rate_dict)` with user rate overrides applied cleanly."""
    tier = resolve_tier(model_id, prompt_context_tokens)
    rate = dict(DEFAULT_RATES[tier])
    overrides = rate_overrides if isinstance(rate_overrides, dict) else {}

    for candidate_key in (tier, (model_id or "").strip(), (model_id or "").strip().lower()):
        patch = overrides.get(candidate_key)
        if not isinstance(patch, dict):
            continue
        for field in RATE_NUMERIC_FIELDS:
            val = patch.get(field)
            if isinstance(val, (int, float)) and val >= 0:
                rate[field] = float(val)
    return tier, rate


def compute_step_cost(
    *,
    model_id: str,
    uncached_input: int = 0,
    cache_read: int = 0,
    output: int = 0,
    cache_write_5m: int = 0,
    cache_write_1h: int = 0,
    legacy_total: int = 0,
    force_high_ctx: bool = False,
    rate_overrides: Optional[Dict[str, Any]] = None,
) -> Tuple[str, float]:
    """Calculate exact USD cost for a single LLM call or aggregated bucket."""
    prompt_ctx = max(0, uncached_input) + max(0, cache_read) + max(0, cache_write_5m) + max(0, cache_write_1h)
    if force_high_ctx:
        prompt_ctx = max(prompt_ctx, 200_001)
    tier, rate = resolve_model_rate(model_id, prompt_ctx, rate_overrides)

    if legacy_total > 0 and uncached_input == 0 and output == 0 and cache_read == 0:
        blended_per_m = (0.85 * float(rate["input"])) + (0.15 * float(rate["output"]))
        return tier, (legacy_total / 1_000_000.0) * blended_per_m

    cw5 = float(rate.get("cache_write_5m", float(rate["input"]) * 1.25))
    cw1 = float(rate.get("cache_write_1h", float(rate["input"]) * 2.0))
    cost = (
        max(0, uncached_input) * float(rate["input"])
        + max(0, cache_read) * float(rate["cache_read"])
        + max(0, cache_write_5m) * cw5
        + max(0, cache_write_1h) * cw1
        + max(0, output) * float(rate["output"])
    ) / 1_000_000.0
    return tier, cost


def effective_rate_table(rate_overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """Return full tier table merged with overrides for UI display and editing."""
    overrides = rate_overrides if isinstance(rate_overrides, dict) else {}
    out: Dict[str, Dict[str, Any]] = {}
    for tier, base in DEFAULT_RATES.items():
        merged = dict(base)
        patch = overrides.get(tier)
        if isinstance(patch, dict):
            for field in RATE_NUMERIC_FIELDS:
                val = patch.get(field)
                if isinstance(val, (int, float)) and val >= 0:
                    merged[field] = float(val)
        out[tier] = merged
    return out


def sanitize_settings(raw: Any) -> Dict[str, Any]:
    """Validate and coerce settings JSON against safe schema bounds."""
    cfg = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return cfg

    for num_key, low, high in (
        ("weekly_cap_usd", 0.1, 100000.0),
        ("sprint_5h_cap_usd", 0.1, 50000.0),
        ("vnd_per_usd", 1000, 1000000),
    ):
        val = raw.get(num_key)
        if isinstance(val, (int, float)) and low <= float(val) <= high:
            cfg[num_key] = float(val) if num_key != "vnd_per_usd" else int(round(val))

    if raw.get("window_mode") in ("rolling_7d", "fixed_week"):
        cfg["window_mode"] = raw["window_mode"]
    if isinstance(raw.get("reset_weekday"), int) and 0 <= raw["reset_weekday"] <= 6:
        cfg["reset_weekday"] = raw["reset_weekday"]
    if isinstance(raw.get("reset_hour"), int) and 0 <= raw["reset_hour"] <= 23:
        cfg["reset_hour"] = raw["reset_hour"]
    if isinstance(raw.get("timezone"), str) and raw["timezone"].strip():
        cfg["timezone"] = raw["timezone"].strip()
    if raw.get("currency") in ("USD", "VND", "BOTH"):
        cfg["currency"] = raw["currency"]
    if isinstance(raw.get("include_external_harnesses"), bool):
        cfg["include_external_harnesses"] = raw["include_external_harnesses"]
    if isinstance(raw.get("exact_only"), bool):
        cfg["exact_only"] = raw["exact_only"]
    if isinstance(raw.get("calibration"), dict):
        cfg["calibration"] = raw["calibration"]

    if isinstance(raw.get("rate_overrides"), dict):
        clean_overrides: Dict[str, Dict[str, float]] = {}
        for k, v in raw["rate_overrides"].items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            entry: Dict[str, float] = {}
            for field in RATE_NUMERIC_FIELDS:
                fv = v.get(field)
                if isinstance(fv, (int, float)) and 0 <= float(fv) <= 500.0:
                    entry[field] = float(fv)
            if entry:
                clean_overrides[k] = entry
        cfg["rate_overrides"] = clean_overrides
    return cfg


def load_settings(data_dir: Path) -> Dict[str, Any]:
    """Load persisted plugin settings or return defaults."""
    path = data_dir / "settings.json"
    if not path.is_file():
        return dict(DEFAULT_SETTINGS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return sanitize_settings(data)
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(data_dir: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge `patch` into settings and persist atomically to `${PLUGIN_DATA}/settings.json`."""
    data_dir.mkdir(parents=True, exist_ok=True)
    current = load_settings(data_dir)
    for k, v in patch.items():
        if k == "rate_overrides" and isinstance(v, dict):
            merged_rates = dict(current.get("rate_overrides") or {})
            for rk, rv in v.items():
                if rv is None:
                    merged_rates.pop(rk, None)
                elif isinstance(rv, dict):
                    merged_rates[rk] = rv
            current["rate_overrides"] = merged_rates
        else:
            current[k] = v
    validated = sanitize_settings(current)
    target = data_dir / "settings.json"
    fd, tmp_path = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=str(data_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(validated, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return validated
