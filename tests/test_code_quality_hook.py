"""Unit tests for scripts/hooks/guard-code-quality.sh."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "scripts" / "hooks" / "guard-code-quality.sh"


def run_hook(payload: str | None = None, args: list[str] | None = None, cwd: Path | None = None) -> dict:
    cmd = ["bash", str(HOOK)] + (args or [])
    res = subprocess.run(
        cmd,
        input=payload,
        text=True,
        capture_output=True,
        cwd=str(cwd) if cwd else None,
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"hook exited {res.returncode}: stderr={res.stderr!r} stdout={res.stdout!r}")
    return json.loads(res.stdout.strip())


def init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=root, check=True)


class GuardCodeQualityHookTests(unittest.TestCase):
    def test_400_line_ceiling_triggers_for_source_and_skips_tests_and_md(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big_ts = root / "big.ts"
            big_ts.write_text("\n".join(f"export const v{i} = {i};" for i in range(405)) + "\n", encoding="utf-8")
            out = run_hook(json.dumps({"cwd": str(root), "tool_input": {"file_path": str(big_ts)}}))
            self.assertIn("systemMessage", out)
            self.assertIn("405 lines", out["systemMessage"])

            big_test = root / "big.test.ts"
            big_test.write_text(big_ts.read_text(encoding="utf-8"), encoding="utf-8")
            self.assertEqual(run_hook(json.dumps({"cwd": str(root), "tool_input": {"file_path": str(big_test)}})), {})

            big_md = root / "notes.md"
            big_md.write_text("\n".join("line" for _ in range(450)) + "\n", encoding="utf-8")
            self.assertEqual(run_hook(json.dumps({"cwd": str(root), "tool_input": {"file_path": str(big_md)}})), {})

    def test_banned_shortcuts_detected_in_new_untracked_ts_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "service.ts"
            bad.write_text(
                "// @ts-ignore comment should be ignored\n"
                "export function run(input: any) {\n"
                "  // @ts-nocheck\n"
                "  const x = input as any;\n"
                "  try { return x; } catch (e) {}\n"
                "}\n",
                encoding="utf-8",
            )
            out = run_hook(json.dumps({"cwd": str(root), "tool_input": {"file_path": str(bad)}}))
            msg = out.get("systemMessage", "")
            self.assertIn("Empty catch {}", msg)
            self.assertIn("`any`", msg)
            self.assertNotIn("@ts-ignore", msg)

            ts_ign = root / "ignore.ts"
            ts_ign.write_text("// header\n@ts-ignore\nexport const ok = 1;\n", encoding="utf-8")
            out2 = run_hook(args=["--file", str(ts_ign)], cwd=root)
            self.assertIn("@ts-ignore", out2.get("systemMessage", ""))

    def test_git_diff_ignores_preexisting_shortcuts_and_flags_newly_added(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_git_repo(root)
            f = root / "legacy.ts"
            f.write_text(
                "export function legacy(x: any) {\n"
                "  try { return x; } catch {}\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "legacy.ts"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)

            # Adding a clean line should NOT flag the pre-existing `any` or empty catch.
            f.write_text(f.read_text(encoding="utf-8") + "export const clean = 1;\n", encoding="utf-8")
            out_clean = run_hook(json.dumps({"cwd": str(root), "tool_input": {"file_path": str(f)}}))
            self.assertEqual(out_clean, {})

            # Adding a new `as any` SHOULD trigger.
            f.write_text(f.read_text(encoding="utf-8") + "export const bad = clean as any;\n", encoding="utf-8")
            out_bad = run_hook(json.dumps({"workspacePaths": [str(root)], "toolCall": {"args": {"TargetFile": str(f)}}}))
            self.assertIn("systemMessage", out_bad)
            self.assertIn("`any`", out_bad["systemMessage"])

    def test_clean_file_and_malformed_json_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean = root / "clean.ts"
            clean.write_text("export function add(a: number, b: number): number {\n  return a + b;\n}\n", encoding="utf-8")
            self.assertEqual(run_hook(json.dumps({"cwd": str(root), "tool_input": {"file_path": str(clean)}})), {})
            self.assertEqual(run_hook("{not valid json"), {})
            self.assertEqual(run_hook(""), {})

    def test_python_empty_catch_not_applicable_and_js_skips_any_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            js_file = root / "helper.js"
            js_file.write_text("export const msg = 'type: any value';\n", encoding="utf-8")
            self.assertEqual(run_hook(args=["--file", str(js_file)], cwd=root), {})


if __name__ == "__main__":
    unittest.main()
