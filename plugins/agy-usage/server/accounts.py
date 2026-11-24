"""Account pool store, Keychain/fallback secret manager, and active profile switcher."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

KEYCHAIN_SERVICE = "agy-usage-pool"
VALID_PROVIDERS, VALID_ROUTING_MODES, VALID_UI_LANGS = ("gemini", "claude", "openai"), ("global_sticky", "priority_failover"), ("vi", "en")
VALID_KINDS = ("antigravity_live", "cli_profile", "newapi_proxy", "openrouter", "direct_api")
VALID_TIERS, VALID_SURFACES = ("PRO", "ULTRA", "PAYG", "PLUS", "FREE", "K12"), ("IDE", "CLI", "Proxy", "API", "WEB", "ADC")
LIMIT_KEYS = ("cap_5h_usd", "cap_daily_usd", "cap_weekly_usd")

_SURFACE_BY_KEY = {s.lower(): s for s in VALID_SURFACES}
_DEFAULT_SURFACE = {"antigravity_live": "IDE", "cli_profile": "CLI", "newapi_proxy": "Proxy", "openrouter": "API", "direct_api": "API"}
_OPENROUTER_BASE = {("openrouter", "claude"): "https://openrouter.ai/api", ("openrouter", "openai"): "https://openrouter.ai/api/v1"}
_PROVIDER_ENV_VARS: Dict[str, Tuple[str, str, str]] = {
    "claude": ("CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"),
    "openai": ("CODEX_HOME", "OPENAI_BASE_URL", "OPENAI_API_KEY"),
    "gemini": ("CLOUDSDK_CONFIG", "GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY"),
}
_STORE_LOCK = threading.RLock()


def _atomic_write_text(target: Path, content: str, mode: Optional[int] = None) -> None:
    """Write `content` atomically to `target` with optional POSIX permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{target.stem}-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _security(*args: str) -> Tuple[bool, str]:
    if sys.platform != "darwin" or os.environ.get("AGY_DISABLE_KEYCHAIN") == "1":
        return False, ""
    try:
        res = subprocess.run(["/usr/bin/security", *args], check=True, capture_output=True, text=True, timeout=5)
        return True, res.stdout.rstrip("\r\n")
    except (subprocess.SubprocessError, OSError):
        return False, ""


def _fallback_secrets(data_dir: Path, update: Optional[Tuple[str, Optional[str]]] = None) -> Dict[str, str]:
    path, secrets = data_dir / "secrets.json", {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                secrets = {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
        except Exception:
            secrets = {}
    if update is not None:
        key, val = update
        if (secrets.pop(key, None) is not None) if val is None else (secrets.__setitem__(key, val) or True):
            _atomic_write_text(path, json.dumps(secrets, indent=2) + "\n", mode=0o600)
    return secrets


def mask_secret(raw: str) -> str:
    """Return a redacted preview of `raw` (e.g. `sk-ab...wxyz`, `****`, or `""`)."""
    val = (raw or "").strip()
    if not val:
        return ""
    if len(val) <= 8:
        return "****"
    return f"{val[:4 if len(val) == 9 else 5]}...{val[-4:]}"


def set_secret(data_dir: Path, account_id: str, secret: str) -> None:
    """Store `secret` in macOS Keychain when available, falling back to `0600` JSON."""
    acc_id = (account_id or "").strip()
    if not acc_id:
        raise ValueError("account_id must be non-empty")
    if not secret:
        delete_secret(data_dir, acc_id)
        return
    with _STORE_LOCK:
        ok, _ = _security("add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", acc_id, "-w", secret)
        if ok:
            _fallback_secrets(data_dir, (acc_id, None))
            return
        _fallback_secrets(data_dir, (acc_id, secret))


def get_secret(data_dir: Path, account_id: str) -> str:
    """Retrieve stored secret for `account_id` from Keychain or fallback file."""
    acc_id = (account_id or "").strip()
    if not acc_id:
        return ""
    ok, val = _security("find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", acc_id, "-w")
    return val if ok else _fallback_secrets(data_dir).get(acc_id, "")


def delete_secret(data_dir: Path, account_id: str) -> None:
    """Delete stored secret for `account_id` from Keychain and fallback file."""
    acc_id = (account_id or "").strip()
    if not acc_id:
        return
    with _STORE_LOCK:
        _security("delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", acc_id)
        _fallback_secrets(data_dir, (acc_id, None))


def _slug(raw: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")[:48]


def _require_choice(val: str, valid: Tuple[str, ...], label: str) -> str:
    if val not in valid:
        raise ValueError(f"Unsupported {label}: {val!r}")
    return val


def _portable_path(path_value: str, home: Path) -> str:
    val = (path_value or "").strip()
    val = val.rstrip("/") if len(val) > 1 else val
    if not val or val == "~" or val.startswith("~/"):
        return val
    try:
        rel = Path(val).resolve().relative_to(home.resolve())
        return "~" if str(rel) == "." else f"~/{rel.as_posix()}"
    except Exception:
        return val


def _shell_path(path_value: str) -> str:
    val = (path_value or "").strip()
    if not val or val == "~":
        return "$HOME" if val == "~" else ""
    if val.startswith("~/"):
        rest = val[2:]
        return f"~/{rest}" if re.fullmatch(r"[A-Za-z0-9._/-]+", rest) else f'"$HOME/{rest.replace(chr(34), chr(92) + chr(34))}"'
    return shlex.quote(val)


def _float_val(val: Any, default: float = 0.0) -> float:
    try:
        return max(0.0, float(val if val is not None else default))
    except (TypeError, ValueError):
        return default


def _clean_manual_quota(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    out: Dict[str, Any] = {}
    for pk in ("pct_5h_remaining", "pct_week_remaining"):
        if raw.get(pk) is not None and raw.get(pk) != "":
            try:
                out[pk] = max(0.0, min(100.0, round(float(raw[pk]), 1)))
            except (TypeError, ValueError):
                pass
    for lk in ("reset_5h_label", "reset_week_label"):
        if isinstance(raw.get(lk), str) and raw[lk].strip():
            out[lk] = raw[lk].strip()[:32]
    return out or None


def _normalize_account(raw: Any, *, now_ts: Optional[float] = None) -> Dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    provider = p if (p := str(src.get("provider") or "gemini").strip().lower()) in VALID_PROVIDERS else "gemini"
    kind = k if (k := str(src.get("kind") or "direct_api").strip().lower()) in VALID_KINDS else "direct_api"
    tier_raw = str(src.get("tier") or ("PRO" if kind in ("antigravity_live", "cli_profile") else "PAYG")).strip().upper()
    tier = tier_raw if tier_raw in VALID_TIERS else "PAYG"
    surface = _SURFACE_BY_KEY.get(str(src.get("surface") or "").strip().lower(), _DEFAULT_SURFACE[kind])
    priority = max(1, min(99, int(_float_val(src.get("priority"), default=10.0))))
    limits_raw = src.get("limits") if isinstance(src.get("limits"), dict) else {}
    acc_id = _slug(str(src.get("id") or src.get("name") or f"{provider}-{kind}")) or f"{provider}-{kind}"
    lq = src.get("last_quota")
    mq = _clean_manual_quota(src.get("manual_quota"))
    rec: Dict[str, Any] = {
        "id": acc_id, "name": str(src.get("name") or acc_id).strip() or acc_id,
        "provider": provider, "kind": kind, "tier": tier, "surface": surface,
        "enabled": bool(src.get("enabled", True)), "priority": priority,
        "base_url": str(src.get("base_url") or "").strip().rstrip("/"), "profile_dir": str(src.get("profile_dir") or "").strip(),
        "masked_key": str(src.get("masked_key") or "").strip(), "has_secret": bool(src.get("has_secret", False)),
        "limits": {lk: _float_val(limits_raw.get(lk)) for lk in LIMIT_KEYS}, "cooldown_until": _float_val(src.get("cooldown_until")),
        "last_quota": dict(lq) if isinstance(lq, dict) else None, "created_at": _float_val(src.get("created_at"), default=(now_ts or time.time())),
    }
    if mq:
        rec["manual_quota"] = mq
    return rec


def _normalize_pool(raw: Any) -> Dict[str, Any]:
    src = dict(raw) if isinstance(raw, dict) else {}
    pinned_map = src.get("pinned_by_provider") if isinstance(src.get("pinned_by_provider"), dict) else {}
    out: Dict[str, Any] = {
        "version": int(src.get("version") or 1),
        "routing_mode": src.get("routing_mode") if src.get("routing_mode") in VALID_ROUTING_MODES else "global_sticky",
        "pinned_account_id": str(src.get("pinned_account_id") or ""),
        "pinned_by_provider": {p: str(pinned_map.get(p) or "") for p in VALID_PROVIDERS},
        "ui_lang": src.get("ui_lang") if src.get("ui_lang") in VALID_UI_LANGS else "vi",
        "accounts": [_normalize_account(a) for a in (src.get("accounts") or []) if isinstance(a, dict)],
    }
    if isinstance(src.get("pool_summary"), dict):
        out["pool_summary"] = dict(src["pool_summary"])
    return out


def _seed_pool(home: Path) -> Dict[str, Any]:
    now = time.time()
    seeds = [
        {"id": "agy-default", "name": "Antigravity Gemini", "provider": "gemini", "kind": "antigravity_live", "tier": "PRO", "surface": "IDE", "priority": 1},
        {"id": "agy-claude-pool", "name": "Antigravity Claude & GPT", "provider": "claude", "kind": "antigravity_live", "tier": "PRO", "surface": "IDE", "priority": 1},
    ]
    if (home / ".claude").exists():
        seeds.append({"id": "claude-cli-main", "name": "Claude Code CLI", "provider": "claude", "kind": "cli_profile", "tier": "PRO", "surface": "CLI", "profile_dir": "~/.claude", "priority": 2})
    if (home / ".codex").exists():
        seeds.append({"id": "codex-cli-main", "name": "Codex CLI", "provider": "openai", "kind": "cli_profile", "tier": "PLUS", "surface": "CLI", "profile_dir": "~/.codex", "priority": 1})
    return {
        "version": 1, "routing_mode": "global_sticky", "pinned_account_id": "agy-default",
        "pinned_by_provider": {"gemini": "agy-default", "claude": "agy-claude-pool", "openai": ""},
        "ui_lang": "vi", "accounts": [_normalize_account(item, now_ts=now) for item in seeds],
    }


def save_pool(data_dir: Path, pool: Dict[str, Any]) -> Dict[str, Any]:
    """Strip any secret keys, normalize, and persist `accounts.json` atomically."""
    normalized = _normalize_pool(pool)
    with _STORE_LOCK:
        _atomic_write_text(data_dir / "accounts.json", json.dumps(normalized, indent=2) + "\n")
    return normalized


def load_pool(data_dir: Path, home_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load `${data_dir}/accounts.json`, auto-seeding only when it does not exist."""
    home = home_dir if home_dir is not None else Path.home()
    path = data_dir / "accounts.json"
    with _STORE_LOCK:
        if not path.is_file():
            return save_pool(data_dir, _seed_pool(home))
        try:
            return _normalize_pool(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return _normalize_pool({})


def upsert_account(data_dir: Path, payload: Dict[str, Any], home_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Create or update an account, store any `api_key` securely, and return updated pool."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    home = home_dir if home_dir is not None else Path.home()
    pool = load_pool(data_dir, home_dir=home)
    accounts: List[Dict[str, Any]] = list(pool["accounts"])
    by_id = {acc["id"]: idx for idx, acc in enumerate(accounts)}

    raw_id = str(payload.get("id") or "").strip()
    if raw_id:
        acc_id = _slug(raw_id)
        if not acc_id:
            raise ValueError("Invalid account id")
        existing = accounts[by_id[acc_id]] if acc_id in by_id else None
    else:
        base = _slug(str(payload.get("name") or f"{payload.get('provider') or 'gemini'}-{payload.get('kind') or 'direct_api'}")) or "account"
        acc_id, suffix, existing = base, 2, None
        while acc_id in by_id:
            acc_id, suffix = f"{base[:42]}-{suffix}", suffix + 1

    merged: Dict[str, Any] = dict(existing) if existing else {}
    provider = _require_choice(str(payload.get("provider") or merged.get("provider") or "").strip().lower(), VALID_PROVIDERS, "provider")
    kind = _require_choice(str(payload.get("kind") or merged.get("kind") or "").strip().lower(), VALID_KINDS, "kind")
    tier_def = "PRO" if kind in ("antigravity_live", "cli_profile") else "PAYG"
    tier = _require_choice(str(payload.get("tier") or merged.get("tier") or tier_def).strip().upper(), VALID_TIERS, "tier")
    surface_key = _require_choice(str(payload.get("surface") or merged.get("surface") or _DEFAULT_SURFACE[kind]).strip().lower(), tuple(_SURFACE_BY_KEY), "surface")

    for field in ("name", "enabled", "priority", "base_url", "cooldown_until"):
        if payload.get(field) is not None:
            merged[field] = payload[field]
    if "last_quota" in payload:
        merged["last_quota"] = payload["last_quota"]
    if "manual_quota" in payload:
        merged["manual_quota"] = _clean_manual_quota(payload["manual_quota"])
    if isinstance(payload.get("limits"), dict):
        merged["limits"] = {**dict(merged.get("limits") or {}), **payload["limits"]}

    profile_dir = _portable_path(str(payload.get("profile_dir") if payload.get("profile_dir") is not None else (merged.get("profile_dir") or "")), home)
    if kind == "cli_profile" and not profile_dir:
        created_dir = home / ".agent-accounts" / provider / acc_id
        created_dir.mkdir(parents=True, exist_ok=True)
        profile_dir = _portable_path(str(created_dir), home)
    if isinstance(raw_key := payload.get("api_key"), str) and raw_key.strip():
        clean_key = raw_key.strip()
        set_secret(data_dir, acc_id, clean_key)
        merged["masked_key"], merged["has_secret"] = mask_secret(clean_key), True

    merged.update({"id": acc_id, "provider": provider, "kind": kind, "tier": tier, "surface": _SURFACE_BY_KEY[surface_key], "profile_dir": profile_dir})
    record = _normalize_account(merged)
    if existing is not None:
        accounts[by_id[acc_id]] = record
    else:
        accounts.append(record)
    pool["accounts"] = accounts
    return save_pool(data_dir, pool)


def delete_account(data_dir: Path, account_id: str) -> Dict[str, Any]:
    """Delete an account and its secret, clearing any matching pins."""
    acc_id = (account_id or "").strip()
    pool = load_pool(data_dir)
    delete_secret(data_dir, acc_id)
    pool["accounts"] = [a for a in pool["accounts"] if a["id"] != acc_id]
    if pool.get("pinned_account_id") == acc_id:
        pool["pinned_account_id"] = ""
    pool["pinned_by_provider"] = {p: ("" if pid == acc_id else pid) for p, pid in pool.get("pinned_by_provider", {}).items()}
    return save_pool(data_dir, pool)


def pin_account(data_dir: Path, account_id: str, routing_mode: Optional[str] = None, home_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Pin an account globally and per-provider, and write `0600` `~/.agent-accounts/active.env`."""
    home = home_dir if home_dir is not None else Path.home()
    pool = load_pool(data_dir, home_dir=home)
    target = next((a for a in pool["accounts"] if a["id"] == account_id), None)
    if target is None:
        raise ValueError(f"Unknown account: {account_id}")
    if routing_mode is not None:
        pool["routing_mode"] = _require_choice(routing_mode, VALID_ROUTING_MODES, "routing_mode")

    provider = target["provider"]
    pool["pinned_account_id"] = account_id
    pool["pinned_by_provider"][provider] = account_id
    base_url = target.get("base_url") or _OPENROUTER_BASE.get((target["kind"], provider), "")
    raw_dir = str(target.get("profile_dir") or "").strip()
    dir_val = str(home) if raw_dir == "~" else (str(home / raw_dir[2:]) if raw_dir.startswith("~/") else raw_dir)
    secret = get_secret(data_dir, account_id)
    dir_var, base_var, key_var = _PROVIDER_ENV_VARS[provider]
    lines = ["# Generated by agy-usage — active account profile", f"export AGY_ACTIVE_ACCOUNT={shlex.quote(account_id)}"]
    for env_name, env_val in ((dir_var, dir_val), (base_var, base_url), (key_var, secret)):
        lines.append(f"export {env_name}={shlex.quote(env_val)}" if env_val else f"unset {env_name}")
    _atomic_write_text(home / ".agent-accounts" / "active.env", "\n".join(lines) + "\n", mode=0o600)
    return save_pool(data_dir, pool)


def set_pool_prefs(data_dir: Path, *, routing_mode: Optional[str] = None, ui_lang: Optional[str] = None) -> Dict[str, Any]:
    """Update pool `routing_mode` and/or `ui_lang` preferences."""
    pool = load_pool(data_dir)
    if routing_mode is not None:
        pool["routing_mode"] = _require_choice(routing_mode, VALID_ROUTING_MODES, "routing_mode")
    if ui_lang is not None:
        pool["ui_lang"] = _require_choice(ui_lang, VALID_UI_LANGS, "ui_lang")
    return save_pool(data_dir, pool)


def build_account_commands(account: Dict[str, Any]) -> Dict[str, str]:
    """Return portable login, launch, and env-source shell commands for `account`."""
    kind, provider, surface = str(account.get("kind") or "direct_api"), str(account.get("provider") or "gemini"), str(account.get("surface") or "API")
    env_source = "source ~/.agent-accounts/active.env"
    if kind == "antigravity_live":
        model_map = {"gemini": "gemini-3-pro-high", "claude": "claude-sonnet-4-6", "openai": "gpt-oss-120b-medium"}
        return {"login_cmd": "agy", "launch_cmd": f"agy --model {model_map.get(provider, 'gemini-3-pro-high')}", "env_source_cmd": env_source}
    if kind == "cli_profile":
        pdir = _shell_path(str(account.get("profile_dir") or ""))
        if provider in ("claude", "openai"):
            env_var, default_dir, sub_cmd, exe = (
                ("CLAUDE_CONFIG_DIR", "~/.claude", "setup-token", "claude") if provider == "claude"
                else ("CODEX_HOME", "~/.codex", "login", "codex")
            )
            prefix = f"{env_var}={pdir or default_dir} "
            return {"login_cmd": f"{prefix}{exe} {sub_cmd}", "launch_cmd": f"{prefix}{exe}", "env_source_cmd": env_source}
        prefix = f"CLOUDSDK_CONFIG={pdir} " if pdir else ""
        return {"login_cmd": f"{prefix}gcloud auth application-default login" if surface == "ADC" else f"{prefix}gemini", "launch_cmd": f"{prefix}gemini", "env_source_cmd": env_source}
    cli_bin = {"claude": "claude", "openai": "codex", "gemini": "gemini"}.get(provider, "claude")
    return {"login_cmd": env_source, "launch_cmd": f"{env_source} && {cli_bin}", "env_source_cmd": env_source}
