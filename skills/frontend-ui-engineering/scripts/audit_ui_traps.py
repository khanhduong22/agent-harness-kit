#!/usr/bin/env python3
"""Static detector for Tailwind v4, Radix, sheet, contrast, chart, and SPA traps."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Tuple

RADIX_IMPORT_RE = re.compile(r"""from\s+["'](?:radix-ui|@radix-ui/)""")
SHORTHAND_DATA_VARIANT_RE = re.compile(
    r"""(?:^|["'\s:\/-])data-(horizontal|vertical|active|checked|open|closed)(?:\/[a-z0-9_-]+)?:"""
)
CUSTOM_VARIANT_RE = re.compile(
    r"@custom-variant\s+(data-[a-z-]+)\s+([^\n;]+(?:\n[^\n;]*)*?);"
)
SHEET_CLAMP_RE = re.compile(r"data-\[side=(?:right|left)\]:(?:[a-z0-9-]+:)*max-w-")
ROOT_BLOCK_RE = re.compile(r":root\s*\{([^}]*)\}", re.DOTALL)
LIGHT_FG_TOKEN_RE = re.compile(
    r"--(success|info|destructive|warning)-foreground\s*:\s*([^;]+);"
)
NEAR_WHITE_VALUE_RE = re.compile(
    r"(?:oklch\(\s*(?:1(?:\.0+)?|0\.9\d*)\b|#(?:fff(?:fff)?|f[89a-f][0-9a-f]{4})\b|\bwhite\b|rgb\(\s*2[45]\d\s*,\s*2[45]\d\s*,\s*2[45]\d)",
    re.IGNORECASE,
)
LINK_BUTTON_NEST_RE = re.compile(
    r"<(?:Link|NavLink)\b(?![^>]*\basChild\b)[^>]*>\s*<Button\b(?![^>]*\basChild\b)",
    re.MULTILINE,
)
ASSETS_ROUTE_RE = re.compile(r"""(?:to|path)\s*[:=]\s*["']/assets["']""")
NGINX_TRY_DIR_RE = re.compile(r"try_files\s+\$uri\s+\$uri/\s+/index\.html\b")


def _extract_jsx_tag_blocks(content: str, tag_name: str) -> List[Tuple[int, str]]:
    """Return `(1_based_line, props_text)` for each `<tag_name ...>` balancing `{...}`."""
    blocks: List[Tuple[int, str]] = []
    pattern = re.compile(rf"<{tag_name}\b")
    for match in pattern.finditer(content):
        idx = match.end()
        brace_depth = 0
        in_quote: str | None = None
        length = len(content)
        while idx < length:
            ch = content[idx]
            if in_quote:
                if ch == "\\" and idx + 1 < length:
                    idx += 2
                    continue
                if ch == in_quote:
                    in_quote = None
            else:
                if ch in ('"', "'", "`"):
                    in_quote = ch
                elif ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    brace_depth = max(0, brace_depth - 1)
                elif ch == ">" and brace_depth == 0:
                    break
            idx += 1
        line_no = content.count("\n", 0, match.start()) + 1
        blocks.append((line_no, content[match.end() : idx]))
    return blocks


def _rel_loc(root: Path, fpath: Path, line_no: int | None = None) -> str:
    try:
        rel = str(fpath.relative_to(root))
    except ValueError:
        rel = str(fpath)
    return f"{rel}:{line_no}" if line_no is not None else rel


def _collect_css_info(style_files: List[Path]) -> Tuple[Dict[str, str], set[str], bool]:
    custom_variants: Dict[str, str] = {}
    light_fg_tones: set[str] = set()
    has_dark_theme = False

    for style_file in style_files:
        css_text = style_file.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"\.dark\s*\{", css_text) or "@custom-variant dark" in css_text:
            has_dark_theme = True
        for m in CUSTOM_VARIANT_RE.finditer(css_text):
            custom_variants[m.group(1)] = m.group(2)
        for root_match in ROOT_BLOCK_RE.finditer(css_text):
            for tok_match in LIGHT_FG_TOKEN_RE.finditer(root_match.group(1)):
                tone, val = tok_match.group(1), tok_match.group(2).strip()
                if NEAR_WHITE_VALUE_RE.search(val):
                    light_fg_tones.add(tone)

    return custom_variants, light_fg_tones, has_dark_theme


def _variant_maps_radix(variant_name: str, variant_expr: str) -> bool:
    if variant_name in ("data-horizontal", "data-vertical"):
        expected = "horizontal" if variant_name == "data-horizontal" else "vertical"
        return "data-orientation" in variant_expr and expected in variant_expr
    expected_state = variant_name.removeprefix("data-")
    return "data-state" in variant_expr and expected_state in variant_expr


def _check_radix_and_css(
    root: Path,
    comp_files: List[Path],
    custom_variants: Dict[str, str],
) -> List[Dict[str, str]]:
    findings: List[Dict[str, str]] = []
    flagged_variants: set[Tuple[str, str]] = set()

    for fpath in comp_files:
        content = fpath.read_text(encoding="utf-8", errors="ignore")
        if not RADIX_IMPORT_RE.search(content):
            continue
        lines = content.splitlines()
        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith(("//", "/*", "*")):
                continue
            for m in SHORTHAND_DATA_VARIANT_RE.finditer(line):
                key = f"data-{m.group(1)}"
                if _variant_maps_radix(key, custom_variants.get(key, "")):
                    continue
                if (str(fpath), key) in flagged_variants:
                    continue
                flagged_variants.add((str(fpath), key))
                findings.append(
                    {
                        "id": "TW4_RADIX_DATA_VARIANT",
                        "severity": "P0",
                        "location": _rel_loc(root, fpath, idx),
                        "issue": f"`{key}:` shorthand has no Tailwind v4 @custom-variant mapping Radix `[data-state]`/`[data-orientation]`.",
                        "fix": "Define `@custom-variant` mapping both Base UI and Radix attributes in index.css, or use explicit `data-[state=...]:`/`data-[orientation=...]:`.",
                    }
                )

        if "tabs" in fpath.stem.lower():
            for line_no, props in _extract_jsx_tag_blocks(content, "TabsPrimitive.Root"):
                if "data-orientation=" in props and not re.search(r"(?<![-\w])orientation\s*=", props):
                    findings.append(
                        {
                            "id": "RADIX_TABS_MISSING_ORIENTATION",
                            "severity": "P0",
                            "location": _rel_loc(root, fpath, line_no),
                            "issue": "TabsPrimitive.Root sets `data-orientation` without passing `orientation={orientation}`.",
                            "fix": "Pass `orientation={orientation}` directly to `<TabsPrimitive.Root>` so DOM attribute and keyboard navigation match.",
                        }
                    )

    dist_dirs = [d for d in (root / "dist" / "assets", root.parent / "dist" / "assets") if d.is_dir()]
    for dist_dir in dist_dirs:
        for css_file in sorted(dist_dir.glob("*.css")):
            compiled = css_file.read_text(encoding="utf-8", errors="ignore")
            if ".data-horizontal\\:flex-col[data-horizontal]" in compiled and "[data-orientation=horizontal]" not in compiled:
                findings.append(
                    {
                        "id": "COMPILED_CSS_RADIX_MISMATCH",
                        "severity": "P0",
                        "location": _rel_loc(root, css_file),
                        "issue": "Compiled CSS contains `[data-horizontal]` without `[data-orientation=horizontal]` selector rules.",
                        "fix": "Update index.css `@custom-variant` or use `data-[orientation=horizontal]:flex-col` and rebuild.",
                    }
                )
    return findings


def _check_component_traps(
    root: Path,
    comp_files: List[Path],
    light_fg_tones: set[str],
    has_dark_theme: bool,
) -> List[Dict[str, str]]:
    findings: List[Dict[str, str]] = []

    for fpath in comp_files:
        content = fpath.read_text(encoding="utf-8", errors="ignore")
        lines = content.splitlines()
        is_sheet_file = any(k in fpath.stem.lower() for k in ("sheet", "drawer"))

        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith(("//", "/*", "*")):
                continue
            if is_sheet_file and SHEET_CLAMP_RE.search(line):
                findings.append(
                    {
                        "id": "SHEET_WIDTH_SPECIFICITY_CLAMP",
                        "severity": "P0",
                        "location": _rel_loc(root, fpath, idx),
                        "issue": "Data-attribute width variant (`data-[side=right]:sm:max-w-*`) out-specifies consumer `sm:max-w-lg`/`2xl` classes.",
                        "fix": "Apply default drawer width conditionally before `className` inside `cn(...)` so tailwind-merge cleanly overrides it.",
                    }
                )
            for tone in sorted(light_fg_tones):
                if re.search(rf"\bbg-{tone}/(?:[1-4]?\d|50)\b", line) and re.search(rf"(?<!dark:)\btext-{tone}-foreground\b", line):
                    findings.append(
                        {
                            "id": "LIGHT_MODE_INVISIBLE_BADGE",
                            "severity": "P0",
                            "location": _rel_loc(root, fpath, idx),
                            "issue": f"Subtle `bg-{tone}/*` paired with near-white `--{tone}-foreground` yields unreadable Light Mode text.",
                            "fix": f"Use high-contrast light/dark palette tokens on `-light`/`-outline` variants instead of `text-{tone}-foreground`.",
                        }
                    )

        for line_no, props in _extract_jsx_tag_blocks(content, "SelectTrigger"):
            if re.search(r"\bflex-1\b", props) and not re.search(r"\bmin-w-0\b", props):
                findings.append(
                    {
                        "id": "FLEX_SELECT_OVERFLOW",
                        "severity": "P1",
                        "location": _rel_loc(root, fpath, line_no),
                        "issue": "`<SelectTrigger>` uses `flex-1` without `min-w-0`, risking horizontal overflow when options are wide.",
                        "fix": "Add `min-w-0` alongside `flex-1` or place the select on its own full-width row inside narrow drawers/cards.",
                    }
                )

        for m in LINK_BUTTON_NEST_RE.finditer(content):
            line_no = content.count("\n", 0, m.start()) + 1
            findings.append(
                {
                    "id": "INVALID_LINK_BUTTON_NESTING",
                    "severity": "P1",
                    "location": _rel_loc(root, fpath, line_no),
                    "issue": "Nested `<Button>` inside `<Link>`/`<NavLink>` produces invalid `<button>`-inside-`<a>` DOM markup.",
                    "fix": "Use `<Button asChild><Link ...>...</Link></Button>` for Radix/shadcn link buttons.",
                }
            )

        if has_dark_theme and re.search(r"""from\s+["']recharts["']""", content):
            for line_no, props in _extract_jsx_tag_blocks(content, "Tooltip"):
                if not re.search(r"\bcontent(?:Style)?\s*=", props):
                    findings.append(
                        {
                            "id": "RECHARTS_DARK_TOOLTIP_UNSTYLED",
                            "severity": "P1",
                            "location": _rel_loc(root, fpath, line_no),
                            "issue": "Recharts `<Tooltip>` lacks `contentStyle`/`content` and renders a stark white popup in Dark Mode.",
                            "fix": "Style `contentStyle` with `var(--popover)`, `var(--border)`, and `var(--popover-foreground)`.",
                        }
                    )

    return findings


def _check_nginx_spa_shadow(root: Path, comp_files: List[Path]) -> List[Dict[str, str]]:
    has_assets_route = any(
        ASSETS_ROUTE_RE.search(p.read_text(encoding="utf-8", errors="ignore"))
        for p in comp_files
    )
    if not has_assets_route:
        return []

    candidates: List[Path] = []
    search_bases = [root] + ([root.parent] if root.name == "src" else [])
    for base in search_bases:
        direct = base / "nginx.conf"
        if direct.is_file():
            candidates.append(direct)
        nginx_dir = base / "nginx"
        if nginx_dir.is_dir():
            candidates.extend(sorted(nginx_dir.glob("*.conf")))

    findings: List[Dict[str, str]] = []
    seen: set[Path] = set()
    for cfg in candidates:
        resolved = cfg.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        text = cfg.read_text(encoding="utf-8", errors="ignore")
        match = NGINX_TRY_DIR_RE.search(text)
        if match and not re.search(r"location\s*=\s*/assets\b", text):
            line_no = text.count("\n", 0, match.start()) + 1
            findings.append(
                {
                    "id": "NGINX_SPA_DIR_SHADOW",
                    "severity": "P0",
                    "location": _rel_loc(root, cfg, line_no),
                    "issue": "`try_files $uri $uri/ /index.html` matches Vite's `/assets/` directory and causes HTTP 403 on hard-refresh of `/assets`.",
                    "fix": "Add exact `location = /assets` + `location = /assets/` fallback blocks serving `/index.html` and drop `$uri/` from `location /`.",
                }
            )
    return findings


def analyze_runtime_traps(
    root: Path,
    comp_files: List[Path],
    style_files: List[Path],
) -> List[Dict[str, str]]:
    """Run deterministic checks for frontend runtime layout, styling, and SPA traps."""
    custom_variants, light_fg_tones, has_dark_theme = _collect_css_info(style_files)
    findings: List[Dict[str, str]] = []
    findings.extend(_check_radix_and_css(root, comp_files, custom_variants))
    findings.extend(_check_component_traps(root, comp_files, light_fg_tones, has_dark_theme))
    findings.extend(_check_nginx_spa_shadow(root, comp_files))
    findings.sort(key=lambda item: (0 if item["severity"] == "P0" else 1, item["location"], item["id"]))
    return findings
