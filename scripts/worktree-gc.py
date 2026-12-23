#!/usr/bin/env python3
"""Safe post-merge garbage collector for git worktrees and merged local branches.

Default mode is dry-run. Pass --apply to remove eligible worktrees and/or
--prune-branches to delete verified-merged local branch refs.

Safety invariants (never violates):
- Never removes on `git push`; only removes worktrees/branches whose HEAD is
  either a strict ancestor of origin/{develop,staging,production,main} or an
  exact `headRefOid` match to a MERGED GitHub PR.
- Never removes worktrees or branches linked to an OPEN GitHub PR.
- Never removes locked worktrees, orphan dirs without `.git`, worktrees with
  real uncommitted edits (only untracked symlinks such as Prisma `.generated`
  are tolerated and safely unlinked without touching symlink targets), or
  worktrees referenced by an active running process.
- Never deletes protected branches (main, master, develop, staging, production)
  or any branch currently checked out in a worktree.
- Uses `refs/heads/<branch>` with `git update-ref -d` so branch/tag name
  collisions never break pruning.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROTECTED_BRANCHES = frozenset({"main", "master", "develop", "staging", "production"})
BASE_REF_CANDIDATES = ("origin/develop", "origin/staging", "origin/production", "origin/main")
LAUNCHD_LABEL = "com.kido.worktree-gc"
LAUNCHD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


@dataclass
class WorktreeDecision:
    path: Path
    repo: Path | None
    branch: str | None
    action: str  # "remove" | "keep"
    reason: str
    symlinks_to_unlink: list[Path] = field(default_factory=list)


@dataclass
class BranchDecision:
    repo: Path
    branch: str
    action: str  # "delete" | "keep"
    reason: str


def run_cmd(
    args: list[str],
    cwd: Path | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("GITHUB_TOKEN", None)
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def git(cwd: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", "-C", str(cwd), *args], timeout=timeout)


def _is_git_repo(path: Path) -> bool:
    return (path / ".git").exists()


def discover_repos(root: Path, scan_parents: list[Path], explicit_repos: list[Path]) -> list[Path]:
    found: set[Path] = set()
    for repo in explicit_repos:
        resolved = repo.expanduser().resolve()
        if _is_git_repo(resolved):
            found.add(resolved)
    for parent in scan_parents:
        resolved_parent = parent.expanduser().resolve()
        if not resolved_parent.is_dir():
            continue
        if _is_git_repo(resolved_parent):
            found.add(resolved_parent)
            continue
        for child in sorted(resolved_parent.iterdir()):
            if child.is_dir() and _is_git_repo(child):
                found.add(child.resolve())
    if root.is_dir():
        for repo_dir in sorted(root.iterdir()):
            if not repo_dir.is_dir() or repo_dir.name == ".DS_Store":
                continue
            for wt in sorted(repo_dir.iterdir()):
                if not wt.is_dir() or not (wt / ".git").exists():
                    continue
                res = git(wt, "rev-parse", "--git-common-dir")
                if res.returncode == 0 and res.stdout.strip():
                    common = Path(res.stdout.strip())
                    if not common.is_absolute():
                        common = (wt / common).resolve()
                    else:
                        common = common.resolve()
                    main_repo = common.parent
                    if _is_git_repo(main_repo):
                        found.add(main_repo)
    return sorted(found)


def parse_worktree_metadata(repo: Path) -> dict[Path, dict[str, Any]]:
    res = git(repo, "worktree", "list", "--porcelain")
    if res.returncode != 0:
        return {}
    meta: dict[Path, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for line in res.stdout.splitlines() + [""]:
        if not line.strip():
            if current and "path" in current:
                meta[Path(current["path"]).resolve()] = current
            current = None
        elif line.startswith("worktree "):
            current = {"path": line[len("worktree "):], "locked": False, "branch": None, "head": None}
        elif current is not None:
            if line.startswith("locked"):
                current["locked"] = True
            elif line.startswith("branch refs/heads/"):
                current["branch"] = line[len("branch refs/heads/"):]
            elif line.startswith("HEAD "):
                current["head"] = line[len("HEAD "):]
    return meta


def list_active_process_lines() -> list[str]:
    try:
        res = run_cmd(["ps", "-eo", "pid,command"], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    my_pid = str(os.getpid())
    out: list[str] = []
    for line in res.stdout.splitlines()[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        pid = stripped.split(None, 1)[0]
        if pid != my_pid:
            out.append(stripped)
    return out


def fetch_pr_states(repo: Path) -> tuple[set[str], dict[str, set[str]], str | None]:
    """Return (open_head_branches, merged_head_oids_by_branch, warning_or_none)."""
    if shutil.which("gh") is None:
        return set(), {}, "gh CLI not found; ancestor-only mode"
    try:
        res = run_cmd(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "all",
                "--limit",
                "500",
                "--json",
                "headRefName,headRefOid,state",
            ],
            cwd=repo,
            timeout=45,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return set(), {}, f"gh pr list failed: {exc}"
    if res.returncode != 0:
        return set(), {}, f"gh pr list rc={res.returncode}: {res.stderr.strip()[:120]}"
    try:
        items = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        return set(), {}, f"gh pr list invalid JSON: {exc}"

    open_branches: set[str] = set()
    merged_oids: dict[str, set[str]] = {}
    for item in items:
        br = item.get("headRefName")
        state = item.get("state")
        oid = item.get("headRefOid")
        if not br or not state:
            continue
        if state == "OPEN":
            open_branches.add(br)
        elif state == "MERGED" and oid:
            merged_oids.setdefault(br, set()).add(oid)
    return open_branches, merged_oids, None


def existing_base_refs(repo: Path) -> list[str]:
    refs: list[str] = []
    for ref in BASE_REF_CANDIDATES:
        if git(repo, "rev-parse", "--verify", "--quiet", ref).returncode == 0:
            refs.append(ref)
    return refs


def is_ancestor_of_any(repo: Path, commit: str, base_refs: list[str]) -> str | None:
    for ref in base_refs:
        if git(repo, "merge-base", "--is-ancestor", commit, ref).returncode == 0:
            return ref
    return None


def classify_dirty_entries(wt: Path) -> tuple[list[Path], list[str]]:
    """Separate untracked symlinks (safe to unlink) from real dirty entries."""
    res = git(wt, "status", "--porcelain", "-z")
    if res.returncode != 0:
        return [], [f"git status failed: {res.stderr.strip()}"]
    symlinks: list[Path] = []
    real_dirty: list[str] = []
    tokens = res.stdout.split("\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        status = entry[:2]
        rel = entry[3:]
        if status and status[0] in ("R", "C") and idx < len(tokens):
            idx += 1  # consume rename/copy source path
        target = wt / rel
        if status == "??" and target.is_symlink():
            symlinks.append(target)
        else:
            real_dirty.append(entry)
    return symlinks, real_dirty


def worktree_age_hours(wt: Path, now: float) -> float:
    timestamps = [wt.stat().st_mtime]
    git_file = wt / ".git"
    if git_file.exists():
        timestamps.append(git_file.stat().st_mtime)
    return max(0.0, (now - max(timestamps)) / 3600.0)


def evaluate_worktree(
    wt: Path,
    *,
    repo: Path | None,
    wt_meta: dict[str, Any] | None,
    base_refs: list[str],
    open_branches: set[str],
    merged_oids: dict[str, set[str]],
    process_lines: list[str],
    min_age_hours: float,
    now: float,
) -> WorktreeDecision:
    if not (wt / ".git").exists():
        return WorktreeDecision(wt, repo, None, "keep", "orphan directory (no .git)")
    if repo is None or wt_meta is None:
        return WorktreeDecision(wt, repo, None, "keep", "not registered in git worktree list")
    branch = wt_meta.get("branch")
    head = wt_meta.get("head")
    if wt_meta.get("locked"):
        return WorktreeDecision(wt, repo, branch, "keep", "locked")
    wt_str = str(wt)
    if any(wt_str in line for line in process_lines):
        return WorktreeDecision(wt, repo, branch, "keep", "referenced by active process")
    if min_age_hours > 0:
        age = worktree_age_hours(wt, now)
        if age < min_age_hours:
            return WorktreeDecision(wt, repo, branch, "keep", f"too recent ({age:.1f}h < {min_age_hours:.1f}h)")
    symlinks, real_dirty = classify_dirty_entries(wt)
    if real_dirty:
        return WorktreeDecision(wt, repo, branch, "keep", f"dirty ({len(real_dirty)} entries)")
    if not head:
        head_res = git(wt, "rev-parse", "--verify", "HEAD")
        if head_res.returncode != 0:
            return WorktreeDecision(wt, repo, branch, "keep", "unborn or invalid HEAD")
        head = head_res.stdout.strip()
    if branch and branch in open_branches:
        return WorktreeDecision(wt, repo, branch, "keep", "open PR")
    anc = is_ancestor_of_any(repo, head, base_refs)
    if anc:
        suffix = f" (+{len(symlinks)} symlink)" if symlinks else ""
        return WorktreeDecision(wt, repo, branch, "remove", f"ancestor of {anc}{suffix}", symlinks)
    if branch and head in merged_oids.get(branch, set()):
        suffix = f" (+{len(symlinks)} symlink)" if symlinks else ""
        return WorktreeDecision(wt, repo, branch, "remove", f"exact headRefOid of merged PR{suffix}", symlinks)
    return WorktreeDecision(wt, repo, branch, "keep", "unmerged (not ancestor and no matching merged PR)")


def evaluate_branches(
    repo: Path,
    *,
    checked_out_branches: set[str],
    base_refs: list[str],
    open_branches: set[str],
    merged_oids: dict[str, set[str]],
) -> list[BranchDecision]:
    res = git(repo, "for-each-ref", "--format=%(refname)|%(objectname)", "refs/heads/")
    if res.returncode != 0:
        return []
    decisions: list[BranchDecision] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        refname, oid = line.split("|", 1)
        branch = refname.removeprefix("refs/heads/")
        if branch in PROTECTED_BRANCHES:
            decisions.append(BranchDecision(repo, branch, "keep", "protected core branch"))
        elif branch in checked_out_branches:
            decisions.append(BranchDecision(repo, branch, "keep", "checked out in worktree"))
        elif branch in open_branches:
            decisions.append(BranchDecision(repo, branch, "keep", "open PR"))
        else:
            anc = is_ancestor_of_any(repo, oid, base_refs)
            if anc:
                decisions.append(BranchDecision(repo, branch, "delete", f"ancestor of {anc}"))
            elif oid in merged_oids.get(branch, set()):
                decisions.append(BranchDecision(repo, branch, "delete", "exact headRefOid of merged PR"))
            else:
                decisions.append(BranchDecision(repo, branch, "keep", "unmerged"))
    return decisions


def cleanup_empty_repo_dirs(root: Path, apply: bool) -> list[Path]:
    removed: list[Path] = []
    if not root.is_dir():
        return removed
    for repo_dir in sorted(root.iterdir()):
        if not repo_dir.is_dir() or repo_dir.name == ".DS_Store":
            continue
        entries = list(repo_dir.iterdir())
        non_ds = [e for e in entries if e.name != ".DS_Store"]
        if non_ds:
            continue
        removed.append(repo_dir)
        if apply:
            for e in entries:
                if e.name == ".DS_Store" and e.is_file():
                    e.unlink()
            repo_dir.rmdir()
    return removed


def render_launchd_plist(
    script_path: Path,
    root: Path,
    scan_parents: list[Path],
    hour: int,
    minute: int,
    min_age_hours: float,
) -> dict[str, Any]:
    python_bin = shutil.which("python3") or "/usr/bin/python3"
    args = [
        python_bin,
        str(script_path),
        "--root",
        str(root),
        "--apply",
        "--prune-branches",
        "--fetch",
        "--min-age-hours",
        str(min_age_hours),
    ]
    for parent in scan_parents:
        args.extend(["--scan-parent", str(parent)])
    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": args,
        "EnvironmentVariables": {"PATH": LAUNCHD_PATH},
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": "/tmp/com.kido.worktree-gc.log",
        "StandardErrorPath": "/tmp/com.kido.worktree-gc.err",
    }


def install_launchd(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        print("launchd installation is supported on macOS only.", file=sys.stderr)
        return 1
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    script_path = Path(__file__).resolve()
    scan_parents = [Path(p).expanduser().resolve() for p in args.scan_parent]
    data = render_launchd_plist(
        script_path=script_path,
        root=Path(args.root).expanduser().resolve(),
        scan_parents=scan_parents,
        hour=args.schedule_hour,
        minute=args.schedule_minute,
        min_age_hours=args.min_age_hours,
    )
    with plist_path.open("wb") as fh:
        plistlib.dump(data, fh)
    uid = os.getuid()
    domain = f"gui/{uid}"
    run_cmd(["launchctl", "bootout", f"{domain}/{LAUNCHD_LABEL}"], timeout=10)
    boot = run_cmd(["launchctl", "bootstrap", domain, str(plist_path)], timeout=10)
    if boot.returncode != 0:
        print(f"ERROR launchctl bootstrap failed: {boot.stderr.strip()}", file=sys.stderr)
        return boot.returncode
    print(f"Installed & loaded LaunchAgent: {plist_path} (daily {args.schedule_hour:02d}:{args.schedule_minute:02d})")
    return 0


def uninstall_launchd() -> int:
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    uid = os.getuid()
    run_cmd(["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"], timeout=10)
    if plist_path.exists():
        plist_path.unlink()
        print(f"Removed LaunchAgent: {plist_path}")
    else:
        print(f"LaunchAgent not present: {plist_path}")
    return 0


def run_gc(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    scan_parents = [Path(p) for p in args.scan_parent]
    explicit_repos = [Path(p) for p in args.include_repo]
    repos = discover_repos(root, scan_parents, explicit_repos)
    process_lines = list_active_process_lines()
    now = time.time()

    repo_meta: dict[Path, dict[Path, dict[str, Any]]] = {}
    repo_bases: dict[Path, list[str]] = {}
    repo_open_prs: dict[Path, set[str]] = {}
    repo_merged_oids: dict[Path, dict[str, set[str]]] = {}

    for repo in repos:
        if args.fetch:
            fr = git(repo, "fetch", "--prune", "origin", timeout=60)
            if fr.returncode != 0:
                print(f"[WARN] fetch failed in {repo.name}: {fr.stderr.strip()[:120]}")
        repo_meta[repo] = parse_worktree_metadata(repo)
        repo_bases[repo] = existing_base_refs(repo)
        if args.no_gh:
            repo_open_prs[repo], repo_merged_oids[repo] = set(), {}
        else:
            op, mo, warn = fetch_pr_states(repo)
            repo_open_prs[repo], repo_merged_oids[repo] = op, mo
            if warn:
                print(f"[WARN] {repo.name}: {warn}")

    # Evaluate worktrees under --root
    wt_decisions: list[WorktreeDecision] = []
    wt_to_repo: dict[Path, Path] = {}
    for repo, entries in repo_meta.items():
        for wt_path in entries:
            wt_to_repo[wt_path] = repo

    if root.is_dir():
        for repo_dir in sorted(root.iterdir()):
            if not repo_dir.is_dir() or repo_dir.name == ".DS_Store":
                continue
            for wt in sorted(repo_dir.iterdir()):
                if not wt.is_dir() or wt.name == ".DS_Store":
                    continue
                resolved_wt = wt.resolve()
                repo = wt_to_repo.get(resolved_wt)
                meta = repo_meta.get(repo, {}).get(resolved_wt) if repo else None
                wt_decisions.append(
                    evaluate_worktree(
                        resolved_wt,
                        repo=repo,
                        wt_meta=meta,
                        base_refs=repo_bases.get(repo, []) if repo else [],
                        open_branches=repo_open_prs.get(repo, set()) if repo else set(),
                        merged_oids=repo_merged_oids.get(repo, {}) if repo else {},
                        process_lines=process_lines,
                        min_age_hours=args.min_age_hours,
                        now=now,
                    )
                )

    removed_wts = 0
    errors = 0
    mode_label = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== worktree-gc ({mode_label}) root={root} ===")
    for dec in wt_decisions:
        tag = "REMOVE" if dec.action == "remove" else "KEEP  "
        print(f"  [{tag}] {dec.path} ({dec.branch or 'detached'}) — {dec.reason}")
        if args.apply and dec.action == "remove" and dec.repo is not None:
            for link in dec.symlinks_to_unlink:
                if link.is_symlink():
                    link.unlink()
            res = git(dec.repo, "worktree", "remove", str(dec.path), timeout=120)
            if res.returncode == 0:
                removed_wts += 1
            else:
                errors += 1
                print(f"    [ERROR] git worktree remove failed: {res.stderr.strip()}")

    if args.apply:
        for repo in repos:
            git(repo, "worktree", "prune")
            # Refresh metadata after worktree removals so freed branches can be pruned
            repo_meta[repo] = parse_worktree_metadata(repo)
        empty_dirs = cleanup_empty_repo_dirs(root, apply=True)
        for d in empty_dirs:
            print(f"  [RMDIR ] {d}")
    else:
        empty_dirs = cleanup_empty_repo_dirs(root, apply=False)
        for d in empty_dirs:
            print(f"  [RMDIR?] {d}")

    deleted_branches = 0
    if args.prune_branches:
        print("=== merged local branches ===")
        for repo in repos:
            checked_out = {
                str(info["branch"])
                for info in repo_meta[repo].values()
                if info.get("branch")
            }
            if not args.apply:
                # Account for worktrees that would be removed in dry-run
                removing = {
                    d.branch for d in wt_decisions if d.repo == repo and d.action == "remove" and d.branch
                }
                checked_out -= removing
            br_decs = evaluate_branches(
                repo,
                checked_out_branches=checked_out,
                base_refs=repo_bases[repo],
                open_branches=repo_open_prs[repo],
                merged_oids=repo_merged_oids[repo],
            )
            to_del = [d for d in br_decs if d.action == "delete"]
            if not to_del:
                continue
            print(f"  [{repo.name}] {len(to_del)} branch(es):")
            for bd in to_del:
                tag = "DELETE" if args.apply else "DEL?  "
                print(f"    [{tag}] {bd.branch} — {bd.reason}")
                if args.apply:
                    dr = git(repo, "update-ref", "-d", f"refs/heads/{bd.branch}")
                    if dr.returncode == 0:
                        deleted_branches += 1
                    else:
                        errors += 1
                        print(f"      [ERROR] update-ref failed: {dr.stderr.strip()}")

    print(
        f"Summary ({mode_label}): worktrees_removed={removed_wts}/"
        f"{sum(1 for d in wt_decisions if d.action == 'remove')}, "
        f"branches_deleted={deleted_branches}, errors={errors}"
    )
    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path.home() / ".agent-worktrees"), help="Worktree root directory")
    parser.add_argument("--scan-parent", action="append", default=[], help="Parent dir containing git repos")
    parser.add_argument("--include-repo", action="append", default=[], help="Explicit git repo path")
    parser.add_argument("--apply", action="store_true", help="Actually remove eligible worktrees/branches")
    parser.add_argument("--prune-branches", action="store_true", help="Also prune verified-merged local branches")
    parser.add_argument("--fetch", action="store_true", help="Run `git fetch --prune origin` per repo first")
    parser.add_argument("--no-gh", action="store_true", help="Skip GitHub PR checks (strict ancestor mode only)")
    parser.add_argument("--min-age-hours", type=float, default=0.0, help="Skip worktrees modified more recently")
    parser.add_argument("--install-launchd", action="store_true", help="Install daily macOS LaunchAgent")
    parser.add_argument("--uninstall-launchd", action="store_true", help="Uninstall macOS LaunchAgent")
    parser.add_argument("--schedule-hour", type=int, default=9, help="LaunchAgent daily hour (0-23)")
    parser.add_argument("--schedule-minute", type=int, default=0, help="LaunchAgent daily minute (0-59)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.install_launchd and args.uninstall_launchd:
        print("Cannot pass both --install-launchd and --uninstall-launchd.", file=sys.stderr)
        return 2
    if args.install_launchd:
        return install_launchd(args)
    if args.uninstall_launchd:
        return uninstall_launchd()
    return run_gc(args)


if __name__ == "__main__":
    raise SystemExit(main())
