"""Quota probing, SSRF-safe URL validation, and live Antigravity quota persistence."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

LIVE_QUOTAS_FILENAME = "live_quotas.json"
DEFAULT_DIRECT_URLS = {"gemini": "https://generativelanguage.googleapis.com", "claude": "https://api.anthropic.com", "openai": "https://api.openai.com"}
_DIRECT_SPECS = {
    "gemini": (DEFAULT_DIRECT_URLS["gemini"], "/v1beta/models", "x-goog-api-key", False),
    "claude": (DEFAULT_DIRECT_URLS["claude"], "/v1/models", "x-api-key", False),
    "openai": (DEFAULT_DIRECT_URLS["openai"], "/v1/models", "Authorization", True),
}
PRIORITY_CLAUDE_MODELS = ("claude-sonnet-4-6", "claude-opus-4-6-thinking", "gpt-oss-120b-medium")
BLOCKED_META_HOSTS = {"metadata", "metadata.google.internal", "metadata.goog", "metadata.azure.internal", "instance-data", "169.254.169.254", "100.100.100.200"}
NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$")


def _normalize_live_quotas(raw: Any) -> Dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    raw_q = data.get("quotas") if isinstance(data.get("quotas"), dict) else {}
    quotas = {
        str(mid): {**{k: v for k, v in q.items() if k not in ("quota_remaining", "quota_resets")}, "quota_remaining": f"{q['quota_remaining']}%" if isinstance(q.get("quota_remaining"), (int, float)) else str(q.get("quota_remaining") or ""), "quota_resets": str(q.get("quota_resets") or "")}
        for mid, q in raw_q.items() if isinstance(q, dict)
    }
    models = data.get("models") if isinstance(data.get("models"), list) else list(quotas.keys())
    dnames, updated = data.get("display_names"), data.get("updated_at")
    return {"models": [str(m) for m in models if str(m)], "display_names": {str(k): str(v) for k, v in dnames.items()} if isinstance(dnames, dict) else {}, "quotas": quotas, "updated_at": float(updated) if isinstance(updated, (int, float)) else 0.0}


def save_live_antigravity_quotas(data_dir: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Persist live Antigravity model quotas atomically to `${data_dir}/live_quotas.json`."""
    doc = _normalize_live_quotas(payload)
    if not isinstance(payload.get("updated_at"), (int, float)):
        doc["updated_at"] = time.time()
    target = data_dir / LIVE_QUOTAS_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".live_quotas-", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return doc


def load_live_antigravity_quotas(data_dir: Path) -> Dict[str, Any]:
    """Load persisted live Antigravity model quotas, or return empty schema."""
    path = data_dir / LIVE_QUOTAS_FILENAME
    try:
        if path.is_file():
            return _normalize_live_quotas(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        pass
    return {"models": [], "display_names": {}, "quotas": {}, "updated_at": 0.0}


def validate_base_url(url: str) -> str:
    """Validate SSRF safety: allow https:// remote or http:// loopback (127.0.0.1/localhost/::1) only."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Base URL must be a non-empty string")
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    scheme, host = (parsed.scheme or "").lower(), (parsed.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("Invalid base URL scheme, host, credentials, query, or fragment")
    _ = parsed.port
    if host in BLOCKED_META_HOSTS or host.startswith("metadata.") or NUMERIC_HOST_RE.fullmatch(host):
        raise ValueError(f"Blocked metadata or numeric host: {host}")
    if scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Plain HTTP is allowed only for localhost or 127.0.0.1")
    try:
        ip = getattr(ipaddress.ip_address(host), "ipv4_mapped", None) or ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved or ((ip.is_private or not ip.is_global) and str(ip) not in ("127.0.0.1", "::1")):
            raise ValueError(f"Blocked non-public IP address: {host}")
    except ValueError as exc:
        if "Blocked" in str(exc):
            raise
    return cleaned.rstrip("/")


def format_countdown(reset_iso: str, now_ts: Optional[float] = None) -> tuple[float, str]:
    """Parse ISO UTC timestamp and return `(reset_epoch_ts, compact_countdown_label)`."""
    if not isinstance(reset_iso, str) or not reset_iso.strip():
        return (0.0, "")
    s = reset_iso.strip()
    try:
        dt = datetime.fromisoformat(f"{s[:-1]}+00:00" if s.endswith("Z") else s)
    except ValueError:
        return (0.0, "")
    reset_ts = (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()
    delta = int(reset_ts - (time.time() if now_ts is None else float(now_ts)))
    if delta <= 0:
        return (reset_ts, "Reset soon")
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    return (reset_ts, f"{days}d {hours}h" if days > 0 else (f"{hours}h {mins}m" if hours > 0 else (f"{mins}m" if mins > 0 else "<1m")))


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        validate_base_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _http_get_json(url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, Dict[str, str], Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "agy-usage/1.0", **headers}, method="GET")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            return exc.code, hdrs, json.loads(raw) if raw.strip() else {}
        except Exception:
            return exc.code, hdrs, {"raw": raw[:200]}


def _snap_spend(usage_snap: Optional[Dict[str, Any]], provider: str, *, use_agy_sprint: bool = False) -> Tuple[float, float, float]:
    if not isinstance(usage_snap, dict):
        return (0.0, 0.0, 0.0)
    q = usage_snap.get("quota") if isinstance(usage_snap.get("quota"), dict) else {}
    daily = usage_snap.get("daily_series") if isinstance(usage_snap.get("daily_series"), list) else []
    latest_daily = float(daily[-1].get("cost_usd") or 0.0) if daily and isinstance(daily[-1], dict) else 0.0
    by_h = usage_snap.get("by_harness") if isinstance(usage_snap.get("by_harness"), dict) else {}
    hkey = {"claude": "claude", "openai": "codex", "gemini": "antigravity"}.get(provider, provider)
    he = by_h.get(hkey) if isinstance(by_h.get(hkey), dict) else {}
    hc = float(he.get("cost_usd") or 0.0)
    if use_agy_sprint:
        return (round(float(q.get("sprint_5h_spent_usd") or 0.0), 4), round(latest_daily, 4), round(float(q.get("weekly_spent_usd") or hc), 4))
    u5 = float(he.get("cost_usd_5h") or (q.get("sprint_5h_spent_usd") if hkey == "antigravity" else 0.0) or 0.0)
    ud = float(he.get("cost_usd_daily") or (min(hc, latest_daily) if daily and hc > 0 else hc))
    return (round(u5, 4), round(ud, 4), round(hc, 4))


def _base_status(now: float, mode: str, status: str = "active", message: str = "", used_5h: float = 0.0, used_daily: float = 0.0) -> Dict[str, Any]:
    return {
        "checked_at": now, "status": status, "mode": mode, "pct_5h_remaining": None, "reset_5h_ts": None, "reset_5h_label": "",
        "pct_week_remaining": None, "reset_week_ts": None, "reset_week_label": "", "balance_pct_remaining": None,
        "balance_text": "", "used_5h_usd": round(used_5h, 4), "used_daily_usd": round(used_daily, 4),
        "models_count": 0, "models_preview": [], "message": message,
    }


def _http_err(res: Dict[str, Any], code: int, body: Any) -> bool:
    if code == 429 or code >= 400 or not isinstance(body, dict):
        res["status"], res["message"] = ("cooldown", "Rate limited (HTTP 429)") if code == 429 else ("error", f"HTTP {code}")
        return True
    return False


def _set_balance(res: Dict[str, Any], avail: float, total: float, sym: str = "$") -> Dict[str, Any]:
    pct = round(max(0.0, min(100.0, (avail / total) * 100.0)), 1) if total > 0 else 0.0
    res["balance_pct_remaining"], res["balance_text"], res["status"] = pct, f"{sym}{avail:.2f} ({pct:.0f}%)", ("low" if pct < 15.0 else "active")
    return res


def _apply_spend_caps(res: Dict[str, Any], account: Dict[str, Any], u5: float, ud: float, period_cost: float = -1.0) -> None:
    limits = account.get("limits") if isinstance(account.get("limits"), dict) else {}
    cap_5h, cap_daily, cap_week = float(limits.get("cap_5h_usd") or 0.0), float(limits.get("cap_daily_usd") or 0.0), float(limits.get("cap_weekly_usd") or 0.0)
    if cap_5h > 0:
        res["pct_5h_remaining"] = max(0.0, min(100.0, round((1.0 - u5 / cap_5h) * 100.0, 1)))
    if cap_week > 0 and period_cost >= 0:
        res["pct_week_remaining"] = max(0.0, min(100.0, round((1.0 - period_cost / cap_week) * 100.0, 1)))
    if res["status"] == "active" and ((cap_5h > 0 and u5 >= cap_5h * 0.9) or (cap_daily > 0 and ud >= cap_daily * 0.9)):
        res["status"] = "low"


def _parse_pct(val: Any) -> Optional[float]:
    try:
        return max(0.0, min(100.0, float(val) if isinstance(val, (int, float)) else float(str(val).strip().rstrip("%"))))
    except Exception:
        return None


def _probe_antigravity(account: Dict[str, Any], data_dir: Path, usage_snap: Optional[Dict[str, Any]], now: float) -> Dict[str, Any]:
    provider = str(account.get("provider") or "gemini").lower()
    u5, ud, _ = _snap_spend(usage_snap, provider, use_agy_sprint=True)
    res, live = _base_status(now, "window_rings", used_5h=u5, used_daily=ud), load_live_antigravity_quotas(data_dir)
    quotas, dnames = live["quotas"], live["display_names"]
    is_cg = lambda m: ("claude" in m.lower() or "gpt" in m.lower())  # noqa: E731
    pool_ids = [m for m in dict.fromkeys([*live["models"], *quotas.keys()]) if (is_cg(m) if provider in ("claude", "openai") else ("gemini" in m.lower() and not is_cg(m)))]
    if provider in ("claude", "openai"):
        pri = [m for m in PRIORITY_CLAUDE_MODELS if m in pool_ids]
        pool_ids = pri + [m for m in pool_ids if m not in pri]
    res["models_count"], res["models_preview"] = len(pool_ids), [dnames.get(m, m) for m in pool_ids[:5]]
    entries = [(pct, *format_countdown(str(quotas[m].get("quota_resets") or ""), now_ts=now)) for m in pool_ids if isinstance(quotas.get(m), dict) and quotas[m].get("quota_remaining", "") != "" and (pct := _parse_pct(quotas[m].get("quota_remaining"))) is not None]
    qsnap = usage_snap.get("quota") if isinstance(usage_snap, dict) and isinstance(usage_snap.get("quota"), dict) else None
    weekly_bound = False
    if entries:
        best_pct, best_ts, best_lbl = min(entries, key=lambda x: (x[0], x[1] or float("inf")))
        if best_ts > now + (5.25 * 3600):
            weekly_bound = True
            res["pct_week_remaining"], res["reset_week_ts"], res["reset_week_label"] = round(best_pct, 1), best_ts, best_lbl
            res["pct_5h_remaining"], res["reset_5h_label"] = 100.0, "5h OK"
        else:
            res["pct_5h_remaining"], res["reset_5h_ts"], res["reset_5h_label"] = round(best_pct, 1), (best_ts if best_ts > 0 else None), best_lbl
    else:
        res["message"] = "Sync via /agy-usage"
        if qsnap is not None:
            res["pct_5h_remaining"], res["reset_5h_label"] = max(0.0, min(100.0, round(100.0 - float(qsnap.get("sprint_5h_pct") or 0.0), 1))), "Est. 5h"
    if not weekly_bound:
        if qsnap is not None:
            wend = float(qsnap.get("week_end_ts") or 0.0)
            res["pct_week_remaining"] = max(0.0, min(100.0, round(100.0 - float(qsnap.get("weekly_pct") or 0.0), 1)))
            res["reset_week_ts"] = wend if wend > 0 else None
            res["reset_week_label"] = format_countdown(datetime.fromtimestamp(wend, tz=timezone.utc).isoformat(), now)[1] if wend > now + 60 else "Rolling 7d"
        else:
            res["pct_week_remaining"], res["reset_week_ts"], res["reset_week_label"] = res["pct_5h_remaining"], res["reset_5h_ts"], res["reset_5h_label"]
    if any(x is not None and x < 20.0 for x in (res["pct_5h_remaining"], res["pct_week_remaining"])):
        res["status"] = "low"
    return res


def _probe_newapi(base_url: str, secret: str, timeout: float, now: float) -> Dict[str, Any]:
    res, url, hdrs = _base_status(now, "balance_bar"), validate_base_url(base_url), {"Authorization": f"Bearer {secret}"}
    code, _, body = _http_get_json(f"{url}/api/usage/token/", hdrs, timeout)
    if code == 404:
        sc, _, sub = _http_get_json(f"{url}/v1/dashboard/billing/subscription", hdrs, timeout)
        if sc == 200 and isinstance(sub, dict):
            granted = float(sub.get("hard_limit_usd") or sub.get("system_hard_limit_usd") or 0.0)
            end_dt = datetime.now(timezone.utc).date()
            uc, _, usg = _http_get_json(f"{url}/v1/dashboard/billing/usage?start_date={end_dt - timedelta(days=90)}&end_date={end_dt}", hdrs, timeout)
            used = float((usg or {}).get("total_usage") or 0.0) / 100.0 if uc == 200 and isinstance(usg, dict) else 0.0
            return _set_balance(res, max(0.0, granted - used), granted)
        code, body = sc, sub
    if _http_err(res, code, body):
        return res
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    if data.get("unlimited_quota"):
        res["balance_pct_remaining"], res["balance_text"] = 100.0, "Unlimited"
        return res
    sym = "¥" if str(data.get("currency") or "").upper() == "CNY" or "¥" in str(data.get("unit") or "") else "$"
    granted, used = float(data.get("total_granted") or 0.0), float(data.get("total_used") or 0.0)
    avail = float(data["total_available"]) if data.get("total_available") is not None else max(0.0, granted - used)
    return _set_balance(res, avail, granted if granted > 0 else (avail + used if avail > 0 else 0.0), sym)


def _probe_openrouter(base_url: str, secret: str, timeout: float, now: float) -> Dict[str, Any]:
    res, url = _base_status(now, "balance_bar"), validate_base_url(base_url or "https://openrouter.ai")
    code, _, body = _http_get_json(f"{url}/api/v1/key", {"Authorization": f"Bearer {secret}"}, timeout)
    if _http_err(res, code, body):
        return res
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    usage, limit = float(data.get("usage") or 0.0), data.get("limit")
    if limit is not None and float(limit) > 0:
        lim = float(limit)
        return _set_balance(res, float(data["limit_remaining"]) if data.get("limit_remaining") is not None else max(0.0, lim - usage), lim)
    res["balance_pct_remaining"], res["balance_text"] = 100.0, f"No limit (${usage:.2f} used)"
    return res


def _probe_direct_api(account: Dict[str, Any], secret: str, u5: float, ud: float, timeout: float, now: float) -> Dict[str, Any]:
    provider, res = str(account.get("provider") or "openai").lower(), _base_status(now, "spend_caps", used_5h=u5, used_daily=ud)
    def_url, models_path, hdr_name, bearer = _DIRECT_SPECS.get(provider, _DIRECT_SPECS["openai"])
    url = validate_base_url(str(account.get("base_url") or "") or def_url)
    path = "/models" if url.endswith(("/v1", "/v1beta")) else models_path
    hdrs = {hdr_name: (f"Bearer {secret}" if bearer else secret), **({"anthropic-version": "2023-06-01"} if provider == "claude" else {})}
    code, r_hdrs, body = _http_get_json(f"{url}{path}", hdrs, timeout)
    if _http_err(res, code, body):
        return res
    raw_models = body.get("models") if provider == "gemini" else body.get("data")
    if isinstance(raw_models, list):
        names = [str(m.get("displayName") or m.get("name") or m.get("id") or "") for m in raw_models if isinstance(m, dict)]
        res["models_count"], res["models_preview"] = len(names), [n for n in names if n][:5]
    rem_req = r_hdrs.get("anthropic-ratelimit-requests-remaining") or r_hdrs.get("x-ratelimit-remaining-requests")
    if rem_req:
        res["message"] = f"Rate rem: {rem_req} reqs"
    _apply_spend_caps(res, account, u5, ud)
    return res


def _probe_cli_profile(account: Dict[str, Any], secret: str, usage_snap: Optional[Dict[str, Any]], home_dir: Optional[Path], now: float) -> Dict[str, Any]:
    provider = str(account.get("provider") or "claude").lower()
    u5, ud, period_cost = _snap_spend(usage_snap, provider, use_agy_sprint=False)
    res, home, raw_dir = _base_status(now, "spend_caps", used_5h=u5, used_daily=ud), home_dir or Path.home(), str(account.get("profile_dir") or "").strip()
    pdir = (home if raw_dir == "~" else (home / raw_dir[2:] if raw_dir.startswith("~/") else Path(raw_dir).expanduser())) if raw_dir else None
    if pdir is None or not pdir.is_dir():
        res["status"], res["message"] = "unconfigured", "Profile directory not found"
        return res
    if not (secret or account.get("has_secret")) and not any((pdir / f).is_file() for f in ("settings.json", ".credentials.json", "auth.json", "credentials.json")):
        res["status"], res["message"] = "unconfigured", "CLI login required"
    _apply_spend_caps(res, account, u5, ud, period_cost=period_cost)
    return res


def _apply_manual_quota(res: Dict[str, Any], account: Dict[str, Any]) -> Dict[str, Any]:
    mq = account.get("manual_quota") if isinstance(account.get("manual_quota"), dict) else None
    if not mq:
        return res
    has_pct = False
    for pk in ("pct_5h_remaining", "pct_week_remaining"):
        if mq.get(pk) is not None:
            res[pk], has_pct = float(mq[pk]), True
    for lk in ("reset_5h_label", "reset_week_label"):
        if isinstance(mq.get(lk), str) and mq[lk].strip():
            res[lk] = mq[lk].strip()
    if has_pct and res.get("mode") in ("spend_caps", "unconfigured"):
        res["mode"] = "window_rings"
    if has_pct and res.get("status") in ("unconfigured", "error"):
        res["status"], res["message"] = "active", "Synced snapshot"
    if any(res.get(pk) is not None and float(res[pk]) < 20.0 for pk in ("pct_5h_remaining", "pct_week_remaining")):
        res["status"] = "low"
    return res


def probe_account_quota(
    account: Dict[str, Any], secret: str, *, data_dir: Path, usage_snap: Optional[Dict[str, Any]] = None,
    home_dir: Optional[Path] = None, timeout: float = 4.0,
) -> Dict[str, Any]:
    """Probe quota, balance, or spend caps for a single account across all 5 account kinds."""
    now, kind, cooldown_until = time.time(), str(account.get("kind") or ""), float(account.get("cooldown_until") or 0.0)
    provider = str(account.get("provider") or "openai").lower()
    default_mode = {"antigravity_live": "window_rings", "newapi_proxy": "balance_bar", "openrouter": "balance_bar"}.get(kind, "spend_caps")
    if cooldown_until > now and kind in ("newapi_proxy", "openrouter", "direct_api"):
        prev = dict(account["last_quota"]) if isinstance(account.get("last_quota"), dict) else _base_status(now, default_mode)
        prev["checked_at"], prev["status"], prev["message"] = now, "cooldown", f"Cooldown ({max(1, int((cooldown_until - now) // 60))}m)"
        return _apply_manual_quota(prev, account)
    if kind in ("newapi_proxy", "openrouter", "direct_api") and not secret:
        u5, ud, _ = _snap_spend(usage_snap, provider, use_agy_sprint=(provider == "gemini")) if kind == "direct_api" else (0.0, 0.0, 0.0)
        return _apply_manual_quota(_base_status(now, default_mode, "unconfigured", "API key not configured", u5, ud), account)
    try:
        dispatch = {
            "antigravity_live": lambda: _probe_antigravity(account, data_dir, usage_snap, now),
            "newapi_proxy": lambda: _probe_newapi(str(account.get("base_url") or ""), secret, timeout, now),
            "openrouter": lambda: _probe_openrouter(str(account.get("base_url") or ""), secret, timeout, now),
            "direct_api": lambda: _probe_direct_api(account, secret, *_snap_spend(usage_snap, provider, use_agy_sprint=(provider == "gemini"))[:2], timeout, now),
            "cli_profile": lambda: _probe_cli_profile(account, secret, usage_snap, home_dir, now),
        }
        res = dispatch[kind]() if kind in dispatch else _base_status(now, default_mode, "error", f"Unknown kind: {kind}")
    except ValueError as exc:
        res = _base_status(now, default_mode, "error", str(exc))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        res = _base_status(now, default_mode, "error", f"Network error: {type(exc).__name__}")
    res = _apply_manual_quota(res, account)
    if cooldown_until > now:
        res["status"], res["message"] = "cooldown", (res["message"] or f"Cooldown ({max(1, int((cooldown_until - now) // 60))}m)")
    return res


def refresh_pool_quotas(
    data_dir: Path, pool: Dict[str, Any], get_secret_fn: Callable[[Path, str], str], *,
    usage_snap: Optional[Dict[str, Any]] = None, account_id: Optional[str] = None, home_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Probe target or all enabled pool accounts in parallel and compute `pool_summary`."""
    accounts: List[Dict[str, Any]] = pool.get("accounts") if isinstance(pool.get("accounts"), list) else []
    targets = [a for a in accounts if a.get("id") == account_id] if account_id else [a for a in accounts if a.get("enabled", True)]
    secrets = {str(a.get("id")): str(get_secret_fn(data_dir, str(a.get("id"))) or "") for a in targets}
    if targets:
        with ThreadPoolExecutor(max_workers=6) as executor:
            futs = {str(a.get("id")): executor.submit(probe_account_quota, a, secrets[str(a.get("id"))], data_dir=data_dir, usage_snap=usage_snap, home_dir=home_dir) for a in targets}
            for acc in targets:
                acc["last_quota"] = futs[str(acc.get("id"))].result()
    now = time.time()
    is_cd = lambda a: float(a.get("cooldown_until") or 0.0) > now or (isinstance(a.get("last_quota"), dict) and a["last_quota"].get("status") == "cooldown")  # noqa: E731
    ready = sum(1 for a in accounts if a.get("enabled", True) and not is_cd(a) and (not isinstance(a.get("last_quota"), dict) or a["last_quota"].get("status") not in ("unconfigured", "error")))
    cooldown = sum(1 for a in accounts if is_cd(a))
    providers = list(dict.fromkeys(str(a.get("provider") or "") for a in accounts if a.get("enabled", True) and a.get("provider")))
    valid_ids = {str(a.get("id")) for a in accounts if a.get("id")}
    pbp = pool.get("pinned_by_provider") if isinstance(pool.get("pinned_by_provider"), dict) else {}
    pinned = {pid for pid in [pool.get("pinned_account_id"), *pbp.values()] if pid and pid in valid_ids}
    pool["pool_summary"] = {"total_accounts": len(accounts), "ready_count": ready, "cooldown_count": cooldown, "pinned_count": len(pinned), "providers_active": providers}
    return pool
