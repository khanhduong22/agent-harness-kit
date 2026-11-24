"""Per-harness JSONL transcript parsers, archive reconcilers, and mtime/size disk cache."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from attribution import extract_workspace_hints_from_text, load_all_antigravity_indexes
from ide_scanner import (
    ANTIGRAVITY_SURFACES,
    MODEL_SEL_RE,
    add_bucket as _add_bucket,
    estimate_transcript_file,
    normalize_agy_model as _normalize_agy_model,
    parse_iso_ts,
    recover_pruned_antigravity_rows,
)

CACHE_VERSION = 3
CLAUDE_USAGE_KEYS = ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens")


def _parse_any_ts(val: Any, fallback: float) -> float:
    if isinstance(val, (int, float)) and val > 0:
        return float(val) / 1000.0 if float(val) > 1e11 else float(val)
    return parse_iso_ts(val) or fallback if isinstance(val, str) else fallback


def scan_antigravity_file(fp: Path, home_dir: Path, harness: str = "antigravity-app") -> Dict[str, Any]:
    """Parse an Antigravity `transcript.jsonl` file into hourly model buckets."""
    conv_id, buckets, hint_lines = fp.parent.parent.parent.name, {}, []
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    active_model = "gemini-pro-default"

    with fp.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh):
            if idx < 60:
                hint_lines.append(line)
            has_ms = "Model Selection" in line
            has_tok = '"input_tokens"' in line or '"cache_read_tokens"' in line or '"output_tokens"' in line
            if not has_ms and not has_tok:
                continue
            try:
                parsed = json.loads(line)
                obj = parsed if isinstance(parsed, dict) else None
            except Exception:
                obj = None
            if has_ms:
                text = obj["content"] if obj and isinstance(obj.get("content"), str) else line
                obj_type = str(obj.get("type") or "") if obj else ""
                if obj_type in ("", "USER_INPUT") or "<USER_SETTINGS_CHANGE>" in text:
                    m = MODEL_SEL_RE.search(text)
                    if m:
                        active_model = _normalize_agy_model(m.group(1))
            if not has_tok or obj is None:
                continue
            raw_model = str(obj.get("model") or "").strip()
            if raw_model:
                active_model = raw_model
            inp, cr, out = int(obj.get("input_tokens") or 0), int(obj.get("cache_read_tokens") or 0), int(obj.get("output_tokens") or 0)
            ts = parse_iso_ts(obj.get("created_at"))
            if (inp == 0 and cr == 0 and out == 0) or ts is None:
                continue
            first_ts = ts if first_ts is None or ts < first_ts else first_ts
            last_ts = ts if last_ts is None or ts > last_ts else last_ts
            _add_bucket(buckets, ts, raw_model or active_model, uncached=inp, cache_read=cr, output=out, high_ctx=1 if (inp + cr) > 200_000 else 0)
    return {"harness": harness, "precision": "exact", "conv_id": conv_id, "title": "", "raw_paths": extract_workspace_hints_from_text("\n".join(hint_lines), home_dir=home_dir), "first_ts": first_ts or 0.0, "last_ts": last_ts or 0.0, "buckets": list(buckets.values())}


def scan_claude_file(fp: Path) -> Dict[str, Any]:
    """Parse a Claude Code session JSONL file, deduplicating streaming chunks by `message.id`."""
    turns: Dict[str, Tuple[float, str, Dict[str, Any], str]] = {}
    fallback_cwd, first_ts, last_ts = "", None, None
    with fp.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"usage"' not in line and '"cwd"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            cwd = str(obj.get("cwd") or "")
            fallback_cwd = fallback_cwd or cwd
            msg = obj.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                continue
            model, ts = str(msg.get("model") or "").strip(), parse_iso_ts(obj.get("timestamp"))
            if model and model != "<synthetic>" and ts is not None:
                turns[str(msg.get("id") or f"line-{len(turns)}")] = (ts, model, msg["usage"], cwd or fallback_cwd)
    buckets: Dict[Tuple[int, str, int], Dict[str, Any]] = {}
    cwds: List[str] = [fallback_cwd] if fallback_cwd else []
    for ts, model, u, cwd in turns.values():
        if cwd and cwd not in cwds:
            cwds.append(cwd)
        inp, cr, out = int(u.get("input_tokens") or 0), int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0)
        cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
        cw1 = int((cc or {}).get("ephemeral_1h_input_tokens") or 0)
        cw5 = int((cc or {}).get("ephemeral_5m_input_tokens") or 0) or (0 if cw1 else int(u.get("cache_creation_input_tokens") or 0))
        if inp == 0 and cr == 0 and out == 0 and cw1 == 0 and cw5 == 0:
            continue
        first_ts = ts if first_ts is None or ts < first_ts else first_ts
        last_ts = ts if last_ts is None or ts > last_ts else last_ts
        _add_bucket(buckets, ts, model, uncached=inp, cache_read=cr, cw5=cw5, cw1=cw1, output=out, high_ctx=1 if (inp + cr + cw5 + cw1) > 200_000 else 0)
    return {"harness": "claude", "precision": "exact", "conv_id": f"claude:{fp.stem}", "title": f"Claude {fp.stem[:8]}", "raw_paths": cwds, "first_ts": first_ts or 0.0, "last_ts": last_ts or 0.0, "buckets": list(buckets.values())}


def scan_codex_file(fp: Path) -> Dict[str, Any]:
    """Parse a Codex session JSONL file using its final cumulative `total_token_usage`."""
    cwd = model = ""
    last_tot: Optional[Dict[str, Any]] = None
    first_ts = last_ts = None
    with fp.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            ts = parse_iso_ts(obj.get("timestamp"))
            if ts is not None:
                first_ts = ts if first_ts is None or ts < first_ts else first_ts
                last_ts = ts if last_ts is None or ts > last_ts else last_ts
            etype, payload = obj.get("type"), obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if etype in ("session_meta", "turn_context"):
                cwd, model = str(payload.get("cwd") or cwd), str(payload.get("model") or model)
            elif etype == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                tot = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                if int(tot.get("total_tokens") or 0) > 0:
                    last_tot = tot
    buckets: Dict[Tuple[int, str, int], Dict[str, Any]] = {}
    if last_tot and last_ts is not None:
        inp, cached = int(last_tot.get("input_tokens") or 0), int(last_tot.get("cached_input_tokens") or 0)
        cw, out, total = int(last_tot.get("cache_write_input_tokens") or 0), int(last_tot.get("output_tokens") or 0), int(last_tot.get("total_tokens") or 0)
        eff_model = model or ("gpt-5.5" if (inp > 0 or out > 0) else "codex-legacy")
        _add_bucket(buckets, last_ts, eff_model, legacy_total=total) if (inp == 0 and out == 0 and total > 0) else _add_bucket(buckets, last_ts, eff_model, uncached=max(0, inp - cached), cache_read=cached, cw5=cw, output=out)
    return {"harness": "codex", "precision": "exact", "conv_id": f"codex:{fp.stem}", "title": f"Codex {fp.stem[:16]}", "raw_paths": [cwd] if cwd else [], "has_model": bool(model), "first_ts": first_ts or 0.0, "last_ts": last_ts or 0.0, "buckets": list(buckets.values())}


def _read_json_dict(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _acc_vec(table: Dict[Any, List[int]], key: Any, vec: Tuple[int, int, int, int]) -> None:
    dst = table.setdefault(key, [0, 0, 0, 0])
    for i in range(4):
        dst[i] += vec[i]


def scan_claude_archives(home: Path, jsonl_records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Reconcile pruned Claude Code sessions from `~/.claude.json` and `stats-cache.json` without double-counting."""
    jsonl_by_model: Dict[str, List[int]] = {}
    jsonl_proj: Dict[Tuple[str, str], List[int]] = {}
    for rec in jsonl_records:
        if rec.get("harness") != "claude":
            continue
        norm_paths = [os.path.normpath(os.path.expanduser(p)) for p in rec.get("raw_paths") or [] if p]
        for b in rec.get("buckets") or []:
            m = str(b.get("model") or "")
            vec = (int(b.get("uncached_input") or 0), int(b.get("cache_read") or 0), int(b.get("cache_write_5m") or 0) + int(b.get("cache_write_1h") or 0), int(b.get("output") or 0))
            _acc_vec(jsonl_by_model, m, vec)
            for np in norm_paths:
                _acc_vec(jsonl_proj, (np, m), vec)

    stats, cfg = _read_json_dict(home / ".claude" / "stats-cache.json"), _read_json_dict(home / ".claude.json")
    default_ts = parse_iso_ts(stats.get("firstSessionDate")) or (time.time() - 60 * 86400)
    daily_weights: Dict[str, List[Tuple[float, int]]] = {}
    for item in stats.get("dailyModelTokens") or []:
        ts = parse_iso_ts(f"{item.get('date')}T12:00:00Z") if isinstance(item, dict) else None
        if ts is not None and isinstance(item.get("tokensByModel"), dict):
            for m, w in item["tokensByModel"].items():
                if isinstance(w, (int, float)) and w > 0:
                    daily_weights.setdefault(str(m), []).append((ts, int(w)))

    out_recs: List[Dict[str, Any]] = []
    allocated: Dict[str, List[int]] = {}
    for raw_proj, pinfo in (cfg.get("projects") if isinstance(cfg.get("projects"), dict) else {}).items():
        lmu = pinfo.get("lastModelUsage") if isinstance(pinfo, dict) else None
        if not isinstance(lmu, dict):
            continue
        norm_p = os.path.normpath(os.path.expanduser(str(raw_proj)))
        proj_tag = hashlib.sha1(norm_p.encode("utf-8")).hexdigest()[:10]
        for m, u in lmu.items():
            if not isinstance(u, dict):
                continue
            j_pm = jsonl_proj.get((norm_p, m), [0, 0, 0, 0])
            delta = tuple(max(0, int(u.get(k) or 0) - j_pm[i]) for i, k in enumerate(CLAUDE_USAGE_KEYS))
            if sum(delta) == 0:
                continue
            _acc_vec(allocated, m, delta)  # type: ignore[arg-type]
            ts = _parse_any_ts(pinfo.get("lastStartTime"), 0.0) or (daily_weights[m][-1][0] if daily_weights.get(m) else default_ts)
            buckets: Dict[Tuple[int, str, int], Dict[str, Any]] = {}
            _add_bucket(buckets, ts, m, uncached=delta[0], cache_read=delta[1], cw5=delta[2], output=delta[3])
            out_recs.append({"harness": "claude", "precision": "estimated", "conv_id": f"claude:archive-proj:{proj_tag}:{m}", "title": f"Claude Archive ({Path(norm_p).name})", "raw_paths": [str(raw_proj)], "first_ts": ts, "last_ts": ts, "buckets": list(buckets.values())})

    for m, u in (stats.get("modelUsage") if isinstance(stats.get("modelUsage"), dict) else {}).items():
        if not isinstance(u, dict):
            continue
        jm, am = jsonl_by_model.get(m, [0, 0, 0, 0]), allocated.get(m, [0, 0, 0, 0])
        rem = [max(0, int(u.get(k) or 0) - jm[i] - am[i]) for i, k in enumerate(CLAUDE_USAGE_KEYS)]
        if sum(rem) == 0:
            continue
        weights = daily_weights.get(m) or [(default_ts, 1)]
        total_w = sum(w for _, w in weights) or 1
        buckets, used = {}, [0, 0, 0, 0]
        for idx, (ts, w) in enumerate(weights):
            part = [rem[i] - used[i] for i in range(4)] if idx == len(weights) - 1 else [int(rem[i] * (w / total_w)) for i in range(4)]
            for i in range(4):
                used[i] += part[i]
            if sum(part) > 0:
                _add_bucket(buckets, ts, m, uncached=part[0], cache_read=part[1], cw5=part[2], output=part[3])
        if buckets:
            ts_vals = [b["hour_ts"] for b in buckets.values()]
            out_recs.append({"harness": "claude", "precision": "estimated", "conv_id": f"claude:archive:{m}", "title": f"Claude Historical Archive ({m})", "raw_paths": [], "first_ts": float(min(ts_vals)), "last_ts": float(max(ts_vals)), "buckets": list(buckets.values())})
    return out_recs


def _enrich_codex_sqlite(home: Path, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Enrich scanned Codex logs from `state_5.sqlite` and recover missing-rollout legacy threads."""
    db_path = home / ".codex" / "state_5.sqlite"
    if not db_path.is_file():
        return records
    rows: List[sqlite3.Row] = []
    for mode in ("mode=ro", "immutable=1"):
        try:
            with closing(sqlite3.connect(f"file:{db_path}?{mode}", uri=True, timeout=2.0)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT id, rollout_path, cwd, title, model, created_at, tokens_used FROM threads").fetchall()
            break
        except sqlite3.Error:
            continue
    if not rows:
        return records

    by_stem = {Path(str(r["rollout_path"])).stem: r for r in rows if r["rollout_path"]}
    by_id = {str(r["id"]): r for r in rows if r["id"]}
    matched_ids: Set[str] = set()
    out_records: List[Dict[str, Any]] = []
    for rec in records:
        if rec.get("harness") != "codex":
            out_records.append(rec)
            continue
        stem = str(rec.get("conv_id") or "")[6:]
        row = by_stem.get(stem) or by_id.get(stem) or next((c for tid, c in by_id.items() if len(tid) >= 8 and stem.endswith(tid)), None)
        if row is None:
            out_records.append(rec)
            continue
        matched_ids.add(str(row["id"]))
        enriched = {**rec, "raw_paths": list(rec.get("raw_paths") or []), "buckets": [dict(b) for b in rec.get("buckets") or []]}
        if (not enriched["title"] or str(enriched["title"]).startswith("Codex ")) and row["title"]:
            enriched["title"] = str(row["title"]).strip()[:80]
        if not enriched["raw_paths"] and row["cwd"]:
            enriched["raw_paths"] = [str(row["cwd"])]
        if row["model"] and not enriched.get("has_model"):
            for b in enriched["buckets"]:
                if b.get("model") in ("", "codex-legacy", "gpt-5.5", "unknown"):
                    b["model"] = str(row["model"])
        out_records.append(enriched)

    for row in rows:
        tid, tok, rpath = str(row["id"] or ""), int(row["tokens_used"] or 0), str(row["rollout_path"] or "")
        if not tid or tid in matched_ids or tok <= 0 or (rpath and Path(rpath).is_file()):
            continue
        ts = _parse_any_ts(row["created_at"], time.time())
        buckets: Dict[Tuple[int, str, int], Dict[str, Any]] = {}
        _add_bucket(buckets, ts, str(row["model"] or "codex-legacy"), legacy_total=tok)
        out_records.append({"harness": "codex", "precision": "estimated", "conv_id": f"codex:{tid}", "title": str(row["title"] or f"Codex {tid[:12]}")[:80], "raw_paths": [str(row["cwd"])] if row["cwd"] else [], "first_ts": ts, "last_ts": ts, "buckets": list(buckets.values())})
    return out_records


def _load_cache(cache_path: Path) -> Dict[str, Any]:
    data = _read_json_dict(cache_path)
    return data if data.get("version") == CACHE_VERSION and isinstance(data.get("files"), dict) else {"version": CACHE_VERSION, "files": {}}


def _save_cache(cache_path: Path, cache: Dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cache-", suffix=".json", dir=str(cache_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, separators=(",", ":"))
        os.replace(tmp_path, cache_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _cached_scan(cached_files: Dict[str, Any], key: str, fp: Path, fn: Any) -> Tuple[Optional[Dict[str, Any]], bool]:
    try:
        st = fp.stat()
    except OSError:
        return None, False
    cached = cached_files.get(key)
    if cached and cached.get("mtime_ns") == st.st_mtime_ns and cached.get("size") == st.st_size:
        return cached, False
    rec = fn(fp)
    rec["mtime_ns"], rec["size"] = st.st_mtime_ns, st.st_size
    cached_files[key] = rec
    return rec, True


def load_records_cached(
    *, data_dir: Path, home: Path, include_external: bool, exact_only: bool = False, db_index: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Collect transcript records across all Antigravity surfaces and external harnesses."""
    cache_path = data_dir / "scan_cache_v3.json"
    cache = _load_cache(cache_path)
    cached_files: Dict[str, Any] = cache["files"]
    dirty = False
    agy_by_id: Dict[str, Dict[str, Any]] = {}

    for sub, harness in ANTIGRAVITY_SURFACES:
        for bdir in glob.glob(str(home / ".gemini" / sub / "brain" / "*")):
            logs_dir = Path(bdir) / ".system_generated" / "logs"
            if not logs_dir.is_dir():
                continue
            cand: Optional[Dict[str, Any]] = None
            t_fp = logs_dir / "transcript.jsonl"
            if t_fp.is_file():
                cand, chg = _cached_scan(cached_files, str(t_fp), t_fp, lambda p, h=harness: scan_antigravity_file(p, home, harness=h))
                dirty = dirty or chg
            if (cand is None or not cand.get("buckets")) and not exact_only:
                for fname in ("transcript_full.jsonl", "transcript.jsonl", "overview.txt"):
                    efp = logs_dir / fname
                    if efp.is_file():
                        est, chg = _cached_scan(cached_files, f"est:{efp}", efp, lambda p, h=harness: estimate_transcript_file(p, home, h))
                        dirty = dirty or chg
                        if est and est.get("buckets"):
                            cand = est
                            break
            if cand is None:
                continue
            cid = str(cand.get("conv_id") or "")
            rank = (2 if cand.get("precision", "exact") == "exact" and cand.get("buckets") else (1 if cand.get("buckets") else 0), len(cand.get("buckets") or []))
            prev = agy_by_id.get(cid)
            prev_rank = (2 if prev.get("precision", "exact") == "exact" and prev.get("buckets") else (1 if prev.get("buckets") else 0), len(prev.get("buckets") or [])) if prev else (-1, -1)
            if rank > prev_rank:
                agy_by_id[cid] = cand

    agy_records = [r for r in agy_by_id.values() if r.get("buckets")]
    if not exact_only:
        seen_ids = {cid for cid, r in agy_by_id.items() if r.get("buckets")}
        exact_agy = [r for r in agy_records if r.get("precision", "exact") == "exact"]
        resolved_idx = db_index if db_index is not None else load_all_antigravity_indexes(home)
        agy_records.extend(recover_pruned_antigravity_rows(resolved_idx, seen_ids, exact_agy))

    ext_records: List[Dict[str, Any]] = []
    if include_external:
        targets = [("claude", Path(p)) for p in glob.glob(str(home / ".claude" / "projects" / "**" / "*.jsonl"), recursive=True)]
        for sub in ("sessions", "archived_sessions"):
            targets.extend(("codex", Path(p)) for p in glob.glob(str(home / ".codex" / sub / "**" / "*.jsonl"), recursive=True))
        for h_name, fp in targets:
            rec, chg = _cached_scan(cached_files, str(fp), fp, scan_claude_file if h_name == "claude" else scan_codex_file)
            dirty = dirty or chg
            if rec:
                ext_records.append(rec)
        ext_records.extend(scan_claude_archives(home, ext_records))
        ext_records = _enrich_codex_sqlite(home, ext_records)

    if dirty:
        _save_cache(cache_path, cache)
    records = agy_records + ext_records
    return [r for r in records if r.get("precision", "exact") == "exact"] if exact_only else records
