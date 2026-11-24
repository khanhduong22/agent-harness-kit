"""Read-only SQLite metadata loader and Git project root attribution."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import unquote, urlparse

EPHEMERAL_MARKERS = (
    "/scratch-workspaces/",
    "/brain/",
    "/.gemini/",
    "/.claude/",
    "/.codex/",
    "/tmp/",
    "/var/folders/",
    "/private/tmp/",
)

WORKTREE_RE = re.compile(r"[/\\]\.agent-worktrees[/\\]([^/\\]+)(?:[/\\].*)?$")
SKIP_TOP_DIRS = {"Library", "Desktop", "Downloads", "Documents", "Applications", "Pictures", "Movies", "Music", "Public", ".Trash"}


@dataclass(frozen=True)
class ProjectRef:
    slug: str
    name: str
    path: str


UNASSIGNED_PROJECT = ProjectRef(slug="unassigned", name="Unassigned / Global Chat", path="")
SCRATCH_PROJECT = ProjectRef(slug="scratch-ephemeral", name="Scratch / Ephemeral", path="")
HOME_ROOT_PROJECT = ProjectRef(slug="home-root", name="~ (Home Root)", path="~")


def _slugify(label: str) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", label.lower()).strip("-")
    return cleaned or "project"


def _uri_to_path(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("file://"):
        parsed = urlparse(s)
        return unquote(parsed.path or "")
    return s


def _shorten_home(path_str: str, home_str: str) -> str:
    if path_str == home_str:
        return "~"
    prefix = home_str.rstrip("/") + "/"
    if path_str.startswith(prefix):
        return "~/" + path_str[len(prefix):]
    return path_str


@lru_cache(maxsize=4096)
def _find_git_root_cached(path_str: str, home_str: str) -> str:
    """Walk upward from `path_str` to find nearest ancestor containing `.git`."""
    cur = path_str
    # If path points to a file inside a repo, start at its parent directory
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    elif not os.path.exists(cur):
        # Walk up until an existing parent exists, or keep synthetic parent
        probe = cur
        while probe and probe != "/" and probe != home_str and not os.path.exists(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        if os.path.exists(probe) and probe != home_str and probe != "/":
            cur = probe
        else:
            return path_str

    while cur and cur != "/" and cur != home_str:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return path_str


def normalize_project_path(raw_uri_or_path: str, home_dir: Optional[Path] = None) -> Optional[ProjectRef]:
    """Normalize a workspace URI/directory path into a canonical `ProjectRef`."""
    home = (home_dir or Path.home()).resolve()
    home_str = str(home)
    raw_path = _uri_to_path(raw_uri_or_path)
    if not raw_path:
        return None

    normalized = os.path.normpath(os.path.expanduser(raw_path))
    if normalized == home_str or normalized == str(home_dir or Path.home()):
        return HOME_ROOT_PROJECT

    # Match isolated worktrees before resolving symlinks or walking .git
    wt_match = WORKTREE_RE.search(normalized)
    if wt_match:
        repo = wt_match.group(1)
        candidate_repo = home / repo
        display_path = _shorten_home(str(candidate_repo), home_str) if candidate_repo.exists() else f"~/.agent-worktrees/{repo}"
        return ProjectRef(slug=_slugify(repo), name=repo, path=display_path)

    lower_norm = normalized.lower()
    if "/scratch-workspaces/" in lower_norm or "/documents/codex/" in lower_norm:
        return SCRATCH_PROJECT

    home_prefix_raw = str(home_dir or Path.home()).rstrip("/") + "/"
    home_prefix_res = home_str.rstrip("/") + "/"
    if normalized.startswith(home_prefix_res):
        rel_lower = normalized[len(home_prefix_res):].lower()
    elif normalized.startswith(home_prefix_raw):
        rel_lower = normalized[len(home_prefix_raw):].lower()
    else:
        rel_lower = lower_norm

    if any(
        rel_lower.startswith(prefix)
        for prefix in (".gemini/", ".claude/", ".codex/", "brain/")
    ) or (
        not normalized.startswith(home_prefix_res)
        and not normalized.startswith(home_prefix_raw)
        and any(marker in lower_norm for marker in EPHEMERAL_MARKERS)
    ):
        return None

    resolved = os.path.realpath(normalized) if os.path.exists(normalized) else normalized
    if resolved == home_str:
        return HOME_ROOT_PROJECT

    git_root = _find_git_root_cached(resolved, home_str)
    if git_root == home_str:
        return HOME_ROOT_PROJECT

    # If the original path did not exist and wasn't a git repo, map to top folder under $HOME
    home_prefix = home_str.rstrip("/") + "/"
    if git_root == resolved and resolved.startswith(home_prefix):
        rel_parts = [p for p in resolved[len(home_prefix):].split("/") if p]
        if rel_parts:
            if rel_parts[0] in SKIP_TOP_DIRS and len(rel_parts) == 1:
                return None
            if not os.path.exists(resolved):
                # Map direct children under $HOME or ~/Documents/<hub>/<repo> gracefully
                base_name = rel_parts[0] if rel_parts[0] not in ("Workspace", "Documents", "Projects", "src") or len(rel_parts) == 1 else rel_parts[1]
                return ProjectRef(slug=_slugify(base_name), name=base_name, path="~/" + base_name)

    repo_name = os.path.basename(git_root.rstrip("/")) or git_root
    return ProjectRef(
        slug=_slugify(repo_name),
        name=repo_name,
        path=_shorten_home(git_root, home_str),
    )


def normalize_project_list(raw_paths: Iterable[str], home_dir: Optional[Path] = None) -> List[ProjectRef]:
    """Normalize and deduplicate workspace paths, dropping unassigned/ephemeral if real repos exist."""
    seen: Dict[str, ProjectRef] = {}
    fallback_scratch: Optional[ProjectRef] = None
    fallback_home: Optional[ProjectRef] = None

    for raw in raw_paths:
        ref = normalize_project_path(raw, home_dir=home_dir)
        if not ref:
            continue
        if ref.slug == SCRATCH_PROJECT.slug:
            fallback_scratch = ref
            continue
        if ref.slug == HOME_ROOT_PROJECT.slug:
            fallback_home = ref
            continue
        if ref.slug not in seen:
            seen[ref.slug] = ref

    if seen:
        return list(seen.values())
    if fallback_home:
        return [fallback_home]
    if fallback_scratch:
        return [fallback_scratch]
    return [UNASSIGNED_PROJECT]


def _parse_workspace_uris(raw_val: str) -> List[str]:
    text = (raw_val or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if isinstance(x, str) and x.strip()]
        if isinstance(parsed, str) and parsed.strip():
            return [parsed.strip()]
    except Exception:
        pass
    return [text] if text.startswith(("file://", "/")) else []


def _read_db_rows(db_path: Path, origin: str = "antigravity") -> Dict[str, Dict[str, Any]]:
    """Read raw rows from one `conversation_summaries.db` without URI chain resolution."""
    if not db_path.is_file():
        return {}
    conn: Optional[sqlite3.Connection] = None
    for mode in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(f"file:{db_path}?{mode}", uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            break
        except sqlite3.Error:
            conn = None
    if conn is None:
        return {}

    rows_by_id: Dict[str, Dict[str, Any]] = {}
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
        sel = [c if c in cols else (f"0 AS {c}" if c == "step_count" else f"'' AS {c}") for c in ("conversation_id", "title", "workspace_uris", "project_id", "parent_conversation_id", "step_count", "last_modified_time", "source")]
        for row in conn.execute(f"SELECT {', '.join(sel)} FROM conversation_summaries").fetchall():
            cid = str(row["conversation_id"] or "")
            if not cid:
                continue
            rows_by_id[cid] = {
                "origin": origin,
                "title": str(row["title"] or ""),
                "uris": _parse_workspace_uris(str(row["workspace_uris"] or "")),
                "project_id": str(row["project_id"] or ""),
                "parent_id": str(row["parent_conversation_id"] or ""),
                "step_count": int(row["step_count"] or 0),
                "last_modified_time": str(row["last_modified_time"] or ""),
                "source": str(row["source"] or ""),
            }
        try:
            for prow in conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall():
                cid, pid = str(prow["conversation_id"] or ""), str(prow["parent_id"] or "")
                if cid in rows_by_id and pid and not rows_by_id[cid]["parent_id"]:
                    rows_by_id[cid]["parent_id"] = pid
        except sqlite3.Error:
            pass
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return rows_by_id


def _resolve_uri_chains(rows_by_id: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Resolve `resolved_uris` via parent chains and sibling `project_id` entries."""
    project_uris_map: Dict[str, List[str]] = {}
    for info in rows_by_id.values():
        pid, uris = str(info.get("project_id") or ""), info.get("uris") or []
        if pid and uris and pid not in project_uris_map:
            project_uris_map[pid] = list(uris)
    for cid, info in rows_by_id.items():
        if info["uris"]:
            continue
        visited: Set[str] = {cid}
        cur_parent = str(info.get("parent_id") or "")
        resolved_uris: List[str] = []
        while cur_parent and cur_parent not in visited:
            visited.add(cur_parent)
            pinfo = rows_by_id.get(cur_parent)
            if not pinfo:
                break
            if pinfo["uris"]:
                resolved_uris = list(pinfo["uris"])
                break
            cur_parent = str(pinfo.get("parent_id") or "")
        if not resolved_uris:
            pid = str(info.get("project_id") or "")
            if pid and pid in project_uris_map:
                resolved_uris = list(project_uris_map[pid])
        info["resolved_uris"] = resolved_uris
    return rows_by_id


def load_antigravity_index(db_path: Path) -> Dict[str, Dict[str, object]]:
    """Load read-only metadata from `conversation_summaries.db` keyed by conversation_id."""
    return _resolve_uri_chains(_read_db_rows(db_path, origin="antigravity"))  # type: ignore[return-value]


def load_all_antigravity_indexes(home: Path) -> Dict[str, Dict[str, Any]]:
    """Merge `conversation_summaries.db` across `.gemini/antigravity`, `-ide`, and `-cli`."""
    merged: Dict[str, Dict[str, Any]] = {}
    for sub, origin in (("antigravity", "antigravity"), ("antigravity-ide", "antigravity-ide"), ("antigravity-cli", "antigravity-cli")):
        for cid, cand in _read_db_rows(home / ".gemini" / sub / "conversation_summaries.db", origin=origin).items():
            if cid not in merged:
                merged[cid] = cand
                continue
            ex = merged[cid]
            ex_u, ca_u = bool(ex.get("uris")), bool(cand.get("uris"))
            prefer_ca = (ca_u and not ex_u) or (ca_u == ex_u and cand["step_count"] > ex["step_count"])
            pri, sec = (cand, ex) if prefer_ca else (ex, cand)
            out = dict(pri)
            for k in ("title", "project_id", "parent_id", "last_modified_time", "source"):
                if not out.get(k) and sec.get(k):
                    out[k] = sec[k]
            if not out.get("uris") and sec.get("uris"):
                out["uris"] = list(sec["uris"])
            out["step_count"] = max(int(ex["step_count"]), int(cand["step_count"]))
            merged[cid] = out
    return _resolve_uri_chains(merged)


def extract_workspace_hints_from_text(text: str, home_dir: Optional[Path] = None) -> List[str]:
    """Fallback regex extraction of project-like directories inside transcript text."""
    home = str((home_dir or Path.home()).resolve())
    escaped = re.escape(home)
    pattern = re.compile(rf"(?:file://)?({escaped}/[^\s\"'\\<>|)`]+)")
    candidates: List[str] = []
    for m in pattern.findall(text):
        cleaned = m.rstrip(".,;:!?")
        rel = cleaned[len(home) + 1:]
        if any(skip.strip("/") in rel.split("/") for skip in EPHEMERAL_MARKERS):
            continue
        parts = [p for p in rel.split("/") if p]
        if parts and parts[0] not in SKIP_TOP_DIRS and not parts[0].startswith("."):
            top = os.path.join(home, parts[0])
            if parts[0] in ("Workspace", "Documents", "Projects", "src") and len(parts) >= 2:
                top = os.path.join(home, parts[0], parts[1])
            candidates.append(top)
    return candidates
