#!/usr/bin/env python3
"""Unit tests for frontend-ui-engineering audit_design_system.py & audit_ui_traps.py."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT_ROOT = Path(__file__).resolve().parent.parent
AUDIT_SCRIPT = (
    KIT_ROOT / "skills" / "frontend-ui-engineering" / "scripts" / "audit_design_system.py"
)
TRAPS_SCRIPT = (
    KIT_ROOT / "skills" / "frontend-ui-engineering" / "scripts" / "audit_ui_traps.py"
)


class AuditDesignSystemTrapsTests(unittest.TestCase):
    def test_traps_module_stays_modular(self) -> None:
        lines = TRAPS_SCRIPT.read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 350)

    def _run_audit(self, target: Path, strict: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, str(AUDIT_SCRIPT), str(target), "--json"]
        if strict:
            cmd.append("--strict")
        return subprocess.run(cmd, capture_output=True, text=True, check=False)

    def test_broken_fixture_triggers_all_traps_and_strict_hold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            (src / "components" / "ui").mkdir(parents=True)
            (src / "components" / "reui").mkdir(parents=True)
            (src / "pages").mkdir(parents=True)
            (root / "dist" / "assets").mkdir(parents=True)

            (src / "index.css").write_text(
                "@import 'tailwindcss';\n"
                ":root {\n"
                "  --success: oklch(0.6 0.16 155);\n"
                "  --success-foreground: oklch(0.985 0.002 247);\n"
                "}\n"
                ".dark {\n"
                "  --popover: oklch(0.19 0.016 256);\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "dist" / "assets" / "index-bad.css").write_text(
                ".data-horizontal\\:flex-col[data-horizontal]{flex-direction:column}",
                encoding="utf-8",
            )
            (src / "components" / "ui" / "tabs.tsx").write_text(
                'import { Tabs as TabsPrimitive } from "radix-ui";\n'
                "export function Tabs({ orientation = 'horizontal', ...props }) {\n"
                '  return <TabsPrimitive.Root data-orientation={orientation} className="data-horizontal:flex-col" {...props} />;\n'
                "}\n"
                "export function TabsTrigger() {\n"
                '  return <TabsPrimitive.Trigger className="data-active:bg-background" />;\n'
                "}\n",
                encoding="utf-8",
            )
            (src / "components" / "ui" / "sheet.tsx").write_text(
                "export function SheetContent({ className }) {\n"
                '  return <div className={"data-[side=right]:sm:max-w-sm " + className} />;\n'
                "}\n",
                encoding="utf-8",
            )
            (src / "components" / "reui" / "badge.tsx").write_text(
                'const cls = "bg-success/10 text-success-foreground dark:text-success";\n',
                encoding="utf-8",
            )
            (src / "pages" / "DemoPage.tsx").write_text(
                'import { Link } from "react-router-dom";\n'
                'import { ResponsiveContainer, BarChart, Tooltip } from "recharts";\n'
                "export function DemoPage() {\n"
                "  return (\n"
                "    <div>\n"
                '      <Link to="/assets">\n'
                "        <Button>Go</Button>\n"
                "      </Link>\n"
                '      <SelectTrigger className="flex-1 h-8" />\n'
                "      <ResponsiveContainer><BarChart><Tooltip formatter={(v) => String(v)} /></BarChart></ResponsiveContainer>\n"
                "    </div>\n"
                "  );\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "nginx.conf").write_text(
                "server {\n"
                "  location / {\n"
                "    try_files $uri $uri/ /index.html;\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )

            proc = self._run_audit(root, strict=True)
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["finish_gate"], "HOLD")
            self.assertGreaterEqual(payload["p0_count"], 5)

            ids = {trap["id"] for trap in payload["runtime_traps"]}
            expected = {
                "TW4_RADIX_DATA_VARIANT",
                "RADIX_TABS_MISSING_ORIENTATION",
                "COMPILED_CSS_RADIX_MISMATCH",
                "SHEET_WIDTH_SPECIFICITY_CLAMP",
                "LIGHT_MODE_INVISIBLE_BADGE",
                "FLEX_SELECT_OVERFLOW",
                "INVALID_LINK_BUTTON_NESTING",
                "RECHARTS_DARK_TOOLTIP_UNSTYLED",
                "NGINX_SPA_DIR_SHADOW",
            }
            self.assertEqual(expected - ids, set())

    def test_clean_fixed_fixture_passes_strict_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            (src / "components" / "ui").mkdir(parents=True)
            (src / "components" / "reui").mkdir(parents=True)
            (src / "pages").mkdir(parents=True)
            (root / "dist" / "assets").mkdir(parents=True)

            (src / "index.css").write_text(
                "@import 'tailwindcss';\n"
                '@custom-variant data-active (&:where([data-active], [data-state="active"]));\n'
                '@custom-variant data-horizontal (&:where([data-horizontal], [data-orientation="horizontal"]));\n'
                ":root {\n"
                "  --success: oklch(0.6 0.16 155);\n"
                "  --success-foreground: oklch(0.985 0.002 247);\n"
                "}\n"
                ".dark {\n"
                "  --popover: oklch(0.19 0.016 256);\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "dist" / "assets" / "index-ok.css").write_text(
                ".data-\\[orientation\\=horizontal\\]\\:flex-col[data-orientation=horizontal]{flex-direction:column}",
                encoding="utf-8",
            )
            (src / "components" / "ui" / "tabs.tsx").write_text(
                'import { Tabs as TabsPrimitive } from "radix-ui";\n'
                "export function Tabs({ orientation = 'horizontal', ...props }) {\n"
                '  return <TabsPrimitive.Root orientation={orientation} data-orientation={orientation} className="data-[orientation=horizontal]:flex-col" {...props} />;\n'
                "}\n"
                "export function TabsTrigger() {\n"
                '  return <TabsPrimitive.Trigger className="data-active:bg-background" />;\n'
                "}\n",
                encoding="utf-8",
            )
            (src / "components" / "ui" / "sheet.tsx").write_text(
                "export function SheetContent({ side = 'right', className }) {\n"
                '  const sideCls = side === "right" ? "inset-y-0 right-0 sm:max-w-md" : "";\n'
                "  return <div className={sideCls + ' ' + className} />;\n"
                "}\n",
                encoding="utf-8",
            )
            (src / "components" / "reui" / "badge.tsx").write_text(
                'const cls = "bg-emerald-500/12 text-emerald-800 dark:text-emerald-300";\n',
                encoding="utf-8",
            )
            (src / "pages" / "DemoPage.tsx").write_text(
                'import { Link } from "react-router-dom";\n'
                'import { ResponsiveContainer, BarChart, Tooltip } from "recharts";\n'
                "export function DemoPage() {\n"
                "  return (\n"
                "    <div>\n"
                '      <Button asChild><Link to="/assets">Go</Link></Button>\n'
                '      <SelectTrigger className="flex-1 min-w-0 h-8" />\n'
                '      <ResponsiveContainer><BarChart><Tooltip formatter={(v) => String(v)} contentStyle={{ backgroundColor: "var(--popover)" }} /></BarChart></ResponsiveContainer>\n'
                "    </div>\n"
                "  );\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "nginx.conf").write_text(
                "server {\n"
                "  location = /assets {\n"
                "    try_files /index.html =404;\n"
                "  }\n"
                "  location / {\n"
                "    try_files $uri /index.html;\n"
                "  }\n"
                "}\n",
                encoding="utf-8",
            )

            proc = self._run_audit(root, strict=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["finish_gate"], "PASS")
            self.assertEqual(payload["p0_count"], 0)
            self.assertEqual(payload["runtime_traps"], [])


if __name__ == "__main__":
    unittest.main()
