#!/usr/bin/env python3
"""Unit tests for skills/op-audit/scripts/quickscan.py."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT_ROOT = Path(__file__).resolve().parent.parent
QUICKSCAN = KIT_ROOT / "skills" / "op-audit" / "scripts" / "quickscan.py"
PG_AUDIT_SQL = KIT_ROOT / "skills" / "op-audit" / "scripts" / "pg_audit.sql"


class QuickscanTests(unittest.TestCase):
    def test_quickscan_stays_modular_under_400_lines(self) -> None:
        line_count = len(QUICKSCAN.read_text(encoding="utf-8").splitlines())
        self.assertLess(line_count, 400)

    def test_detects_planted_hotspots_and_ignores_vendored_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"dependencies": {"next": "16.0.0", "@nestjs/core": "11.0.0"}}),
                encoding="utf-8",
            )
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "pr.yml").write_text(
                "on:\n  pull_request_target:\n    types: [opened]\n",
                encoding="utf-8",
            )

            admin_ctrl = root / "src" / "modules" / "admin" / "users-admin.controller.ts"
            admin_ctrl.parent.mkdir(parents=True)
            admin_ctrl.write_text(
                "@Controller('users')\n@UseGuards(JwtAuthGuard)\nexport class UsersAdminController {\n"
                "  role = req.user.role || 'USER';\n"
                "  sign() { return jwtService.sign({ sub: 1 }, { secret: 'dev-secret' }); }\n"
                "}\n",
                encoding="utf-8",
            )

            dto = root / "src" / "modules" / "users" / "query.dto.ts"
            dto.parent.mkdir(parents=True)
            dto.write_text("export class QueryDto {\n  perPage?: number;\n}\n", encoding="utf-8")

            proxy = root / "src" / "proxy.ts"
            proxy.write_text(
                "export function proxy() {\n"
                "  headers.set('Cache-Control', 'private, no-store');\n"
                "  headers.set('Content-Security-Policy', `frame-ancestors 'self' ${cmsUrl}`);\n"
                "}\n",
                encoding="utf-8",
            )

            mig = root / "prisma" / "migrations" / "001" / "migration.sql"
            mig.parent.mkdir(parents=True)
            mig.write_text("CREATE INDEX CONCURRENTLY idx_bad ON users(id);\n", encoding="utf-8")

            god = root / "src" / "big-service.ts"
            god.write_text("export const x = 1;\n" * 420, encoding="utf-8")

            nm = root / "node_modules" / "pkg" / "ignored-admin.controller.ts"
            nm.parent.mkdir(parents=True)
            nm.write_text(
                "@UseGuards(JwtAuthGuard)\nexport class IgnoredController {}\n" * 450,
                encoding="utf-8",
            )

            proc = subprocess.run(
                [sys.executable, str(QUICKSCAN), str(root), "--format", "json", "--god-lines", "400"],
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(proc.stdout)
            self.assertIn("Next.js", data["stack"])
            self.assertIn("NestJS", data["stack"])

            god_files = [item["file"] for item in data["god_files"]]
            self.assertEqual(god_files, ["src/big-service.ts"])

            findings = data["findings"]
            for expected_rule in (
                "admin-controller-missing-role-guard",
                "default-role-fallback",
                "hardcoded-jwt-secret",
                "uncapped-pagination-dto",
                "middleware-no-store",
                "csp-frame-ancestors-leak",
                "prisma-concurrently-in-migration",
                "gha-pull-request-target",
            ):
                self.assertIn(expected_rule, findings, f"missing finding {expected_rule}")

            all_files = [hit["file"] for hits in findings.values() for hit in hits]
            self.assertFalse(any("node_modules" in path for path in all_files))

            md_proc = subprocess.run(
                [sys.executable, str(QUICKSCAN), str(root), "--format", "markdown"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("# op-audit Static Quickscan", md_proc.stdout)
            self.assertIn("admin-controller-missing-role-guard", md_proc.stdout)

    def test_pg_audit_sql_uses_one_based_indkey_array_and_checks_pg_settings(self) -> None:
        sql = PG_AUDIT_SQL.read_text(encoding="utf-8")
        self.assertIn("string_to_array(ix.indkey::text, ' ')", sql)
        self.assertNotIn("ix.indkey::int2[]", sql)
        self.assertIsNone(re.search(r"ix\.indkey\s*::\s*int2\[\]", sql))
        self.assertIn("FROM pg_settings", sql)
        for setting in (
            "shared_buffers",
            "work_mem",
            "effective_cache_size",
            "random_page_cost",
            "max_connections",
        ):
            self.assertIn(setting, sql)


if __name__ == "__main__":
    unittest.main()
