"""Unit tests for scripts/worktree-gc.py safety invariants."""

from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
GC_PATH = ROOT / "scripts" / "worktree-gc.py"

spec = importlib.util.spec_from_file_location("worktree_gc", str(GC_PATH))
assert spec is not None and spec.loader is not None
gc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gc)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo_with_origin(tmp: Path) -> tuple[Path, Path]:
    origin = tmp / "origin.git"
    repo = tmp / "my-repo"
    subprocess.run(["git", "init", "--bare", "-b", "develop", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "push", "-u", "origin", "develop")
    return repo, origin


class WorktreeGcTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wt-gc-test-")
        self.tmp = Path(self._tmp.name)
        self.wt_root = self.tmp / "worktrees"
        self.wt_root.mkdir()
        self.repo, self.origin = _init_repo_with_origin(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _add_worktree(self, name: str, branch: str) -> Path:
        wt = self.wt_root / "my-repo" / name
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(self.repo, "worktree", "add", "-b", branch, str(wt), "origin/develop")
        return wt

    def test_removes_merged_and_symlink_only_preserves_target(self) -> None:
        gen_target = self.repo / ".generated"
        gen_target.mkdir()
        sentinel = gen_target / "client.ts"
        sentinel.write_text("export const ok = true;\n", encoding="utf-8")

        wt_clean = self._add_worktree("clean-merged", "feature/clean-merged")
        wt_sym = self._add_worktree("sym-merged", "feature/sym-merged")
        (wt_sym / ".generated").symlink_to(gen_target)

        wt_dirty = self._add_worktree("dirty-merged", "feature/dirty-merged")
        (wt_dirty / "README.md").write_text("wip\n", encoding="utf-8")

        wt_locked = self._add_worktree("locked-merged", "feature/locked-merged")
        _git(self.repo, "worktree", "lock", str(wt_locked))

        wt_unmerged = self._add_worktree("unmerged", "feature/unmerged")
        (wt_unmerged / "new.txt").write_text("unmerged\n", encoding="utf-8")
        _git(wt_unmerged, "add", "new.txt")
        _git(wt_unmerged, "commit", "-m", "unmerged commit")

        wt_open = self._add_worktree("open-pr", "feature/open-pr")

        def fake_prs(_repo: Path):
            return {"feature/open-pr"}, {}, None

        # Dry-run removes nothing
        with mock.patch.object(gc, "fetch_pr_states", side_effect=fake_prs):
            rc = gc.main(["--root", str(self.wt_root), "--prune-branches"])
        self.assertEqual(rc, 0)
        self.assertTrue(wt_clean.exists())
        self.assertTrue(wt_sym.exists())

        # Apply removes only clean-merged and sym-merged (without touching target!)
        with mock.patch.object(gc, "fetch_pr_states", side_effect=fake_prs):
            rc = gc.main(["--root", str(self.wt_root), "--apply", "--prune-branches"])
        self.assertEqual(rc, 0)
        self.assertFalse(wt_clean.exists())
        self.assertFalse(wt_sym.exists())
        self.assertTrue(sentinel.exists(), "symlink target in main repo MUST stay intact")
        self.assertTrue(wt_dirty.exists())
        self.assertTrue(wt_locked.exists())
        self.assertTrue(wt_unmerged.exists())
        self.assertTrue(wt_open.exists())

        branches = set(_git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines())
        self.assertNotIn("feature/clean-merged", branches)
        self.assertNotIn("feature/sym-merged", branches)
        self.assertIn("feature/dirty-merged", branches)
        self.assertIn("feature/locked-merged", branches)
        self.assertIn("feature/unmerged", branches)
        self.assertIn("feature/open-pr", branches)
        self.assertIn("develop", branches)

    def test_squash_merged_oid_match_and_tag_collision(self) -> None:
        wt_sq = self._add_worktree("squash-ok", "feature/squash-ok")
        (wt_sq / "feat.txt").write_text("ok\n", encoding="utf-8")
        _git(wt_sq, "add", "feat.txt")
        _git(wt_sq, "commit", "-m", "squash me")
        sq_oid = _git(wt_sq, "rev-parse", "HEAD")

        # Create a branch whose exact HEAD matches a colliding tag name
        _git(self.repo, "branch", "release/dup-tag", "origin/develop")
        _git(self.repo, "tag", "release/dup-tag", "origin/develop")

        # Mismatched OID must NOT be deleted
        wt_mismatch = self._add_worktree("squash-mismatch", "feature/squash-mismatch")
        (wt_mismatch / "extra.txt").write_text("newer\n", encoding="utf-8")
        _git(wt_mismatch, "add", "extra.txt")
        _git(wt_mismatch, "commit", "-m", "newer commit after PR")

        def fake_prs(_repo: Path):
            return (
                set(),
                {
                    "feature/squash-ok": {sq_oid},
                    "feature/squash-mismatch": {"0" * 40},
                },
                None,
            )

        with mock.patch.object(gc, "fetch_pr_states", side_effect=fake_prs):
            rc = gc.main(["--root", str(self.wt_root), "--apply", "--prune-branches"])
        self.assertEqual(rc, 0)
        self.assertFalse(wt_sq.exists())
        self.assertTrue(wt_mismatch.exists())

        # Branch deleted cleanly while colliding tag survives
        heads = _git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/").splitlines()
        tags = _git(self.repo, "for-each-ref", "--format=%(refname)", "refs/tags/").splitlines()
        self.assertNotIn("refs/heads/release/dup-tag", heads)
        self.assertIn("refs/tags/release/dup-tag", tags)
        self.assertNotIn("refs/heads/feature/squash-ok", heads)
        self.assertIn("refs/heads/feature/squash-mismatch", heads)

    def test_respects_active_process_and_min_age(self) -> None:
        wt_proc = self._add_worktree("active-proc", "feature/active-proc")
        wt_fresh = self._add_worktree("fresh", "feature/fresh")

        with (
            mock.patch.object(gc, "fetch_pr_states", return_value=(set(), {}, None)),
            mock.patch.object(gc, "list_active_process_lines", return_value=[f"99999 node {wt_proc}/server.js"]),
        ):
            rc = gc.main(["--root", str(self.wt_root), "--apply", "--min-age-hours", "24"])
        self.assertEqual(rc, 0)
        self.assertTrue(wt_proc.exists())
        self.assertTrue(wt_fresh.exists())

    def test_render_launchd_plist_contains_safe_flags(self) -> None:
        plist = gc.render_launchd_plist(
            script_path=GC_PATH,
            root=Path("/tmp/wt"),
            scan_parents=[Path("/tmp/ws")],
            hour=9,
            minute=15,
            min_age_hours=24.0,
        )
        self.assertEqual(plist["Label"], "com.kido.worktree-gc")
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 9, "Minute": 15})
        args = plist["ProgramArguments"]
        self.assertIn("--apply", args)
        self.assertIn("--prune-branches", args)
        self.assertIn("--fetch", args)
        self.assertIn("--scan-parent", args)
        self.assertIn("/opt/homebrew/bin", plist["EnvironmentVariables"]["PATH"])


if __name__ == "__main__":
    unittest.main()
