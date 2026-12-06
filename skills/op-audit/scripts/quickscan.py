#!/usr/bin/env python3
"""Zero-dependency static takeover quickscan for op-audit."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git", "node_modules", ".next", "dist", "build", "coverage",
    ".turbo", ".cache", "vendor", "__pycache__", ".venv", "venv", "out",
    ".generated",
}
LOCKFILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock",
    "bun.lockb", "poetry.lock", "Cargo.lock", "composer.lock", "go.sum",
}
SOURCE_EXTS = {
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".py", ".go", ".rs", ".php", ".rb", ".java", ".sql",
}
TEST_RE = re.compile(r"(?:\.spec\.|\.test\.|__tests__|/tests?/|/e2e/)")
MAX_BYTES = 1_048_576
LINK_TAG_RE = re.compile(r"<Link\b[^>]*>", re.DOTALL)
GUARD_ROLE_RE = re.compile(r"(?:AdminGuard|RolesGuard|@Roles\s*\()")


def is_ignored(rel: Path) -> bool:
    return any(p in SKIP_DIRS for p in rel.parts) or rel.name in LOCKFILES or rel.name.endswith((".min.js", ".min.css", ".map"))


def is_text_source(path: Path) -> bool:
    if path.suffix.lower() in SOURCE_EXTS | {".json", ".yml", ".yaml", ".prisma"}:
        return True
    return path.name in {"Dockerfile", ".gitignore", ".env.example"}


def detect_stack(root: Path) -> list[str]:
    signals: set[str] = set()
    for pkg in root.glob("package.json"):
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
            deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
            checks = {
                "next": "Next.js", "@nestjs/core": "NestJS", "@strapi/strapi": "Strapi",
                "react": "React", "express": "Express", "fastify": "Fastify",
                "hono": "Hono", "prisma": "Prisma", "drizzle-orm": "Drizzle",
                "typeorm": "TypeORM", "tailwindcss": "Tailwind CSS", "redis": "Redis", "ioredis": "Redis",
            }
            for k, label in checks.items():
                if k in deps:
                    signals.add(label)
        except (OSError, json.JSONDecodeError):
            pass
    markers = [
        ("composer.json", "PHP/Laravel"), ("pyproject.toml", "Python"),
        ("requirements.txt", "Python"), ("go.mod", "Go"), ("Cargo.toml", "Rust"),
        ("Dockerfile", "Docker"), ("docker-compose.yml", "Docker Compose"), (".github/workflows", "GitHub Actions"),
    ]
    for rel, label in markers:
        if (root / rel).exists():
            signals.add(label)
    if list(root.glob("**/schema.prisma")) or list(root.glob("**/*.prisma")):
        signals.add("Prisma")
    return sorted(signals)


def line_at(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def add_hit(bucket: dict[str, list[dict[str, Any]]], rule: str, pillar: str, sev: str, rel: str, line: int, msg: str, max_hits: int) -> None:
    hits = bucket.setdefault(rule, [])
    if len(hits) < max_hits:
        hits.append({"pillar": pillar, "severity": sev, "file": rel, "line": line, "detail": msg})


def scan_patterns(rel: str, text: str, bucket: dict[str, list[dict[str, Any]]], max_hits: int) -> dict[str, int]:
    lower = rel.lower()
    is_test = bool(TEST_RE.search(f"/{lower}"))
    is_code = rel.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".py", ".go", ".php"))
    counts = {"link_tags": 0, "direct_next_link": 0}

    if is_code and not is_test:
        counts["link_tags"] = len(LINK_TAG_RE.findall(text))
        if re.search(r"from\s+['\"]next/link['\"]", text):
            counts["direct_next_link"] = 1
        for m in LINK_TAG_RE.finditer(text):
            tag = m.group(0)
            if re.search(r"\bprefetch(?:\s*=\s*\{?\s*true\s*\}?)?(?=[\s/>])", tag) and "prefetch={false}" not in tag:
                add_hit(bucket, "link-prefetch-true", "edge_frontend", "MEDIUM", rel, line_at(text, m.start()), "<Link> enables eager viewport/true prefetch", max_hits)

        if "admin" in lower and "controller.ts" in lower and "@UseGuards(" in text and not GUARD_ROLE_RE.search(text):
            m = re.search(r"@UseGuards\([^)]*\)", text)
            add_hit(bucket, "admin-controller-missing-role-guard", "security", "CRITICAL", rel, line_at(text, m.start()) if m else 1, "Admin controller uses @UseGuards without Admin/Roles guard", max_hits)

        for rule, pillar, sev, pat, msg in [
            ("default-role-fallback", "security", "HIGH", r"(?:req\.user\.role\s*\|\||userRole\s*=\s*['\"]USER['\"])", "Silent role coercion to default 'USER'"),
            ("hardcoded-jwt-secret", "security", "CRITICAL", r"(?:jwtService|jwt)\.(?:sign|verify)\([^;]{0,180}secret\s*:\s*['\"][^'\"]+['\"]", "Hardcoded JWT secret literal in sign/verify"),
            ("ssrf-fetch-candidate", "security", "HIGH", r"fetch\(\s*(?:req\.query|request\.query|searchParams\.get\(['\"]url['\"]\)|query\.url|body\.url)", "Outbound fetch() on caller-supplied URL parameter"),
            ("unsafe-html-or-eval", "security", "HIGH", r"(?:dangerouslySetInnerHTML|\.innerHTML\s*=|\beval\s*\()", "Potential XSS or dynamic code evaluation sink"),
            ("csp-frame-ancestors-leak", "security", "MEDIUM", r"frame-ancestors\s+['\"]self['\"]\s+(?:\$\{|https?://)", "CSP frame-ancestors exposes internal origin"),
            ("middleware-no-store", "edge_frontend", "HIGH", r"private\s*,\s*no-store", "Middleware/proxy emits private, no-store blocking CDN/bfcache"),
            ("in-memory-map-cache", "database_backend", "MEDIUM", r"new\s+Map<[^>]*>\(|new\s+Map\(\)", "Per-process Map found (verify if shared cache/Redis needed)"),
            ("raw-sql-offset", "database_backend", "MEDIUM", r"\bOFFSET\s+\$?\{?[a-zA-Z0-9_]+", "SQL OFFSET pagination (check table size, caps & cursor fallback)"),
            ("prisma-include-user-true", "security", "HIGH", r"include:\s*\{\s*user:\s*true", "Prisma include: { user: true } risks PII/secret exposure"),
            ("empty-catch-block", "architecture_hygiene", "MEDIUM", r"catch\s*(?:\([^)]*\))?\s*\{\s*\}", "Empty catch block silently swallows errors"),
            ("ts-ignore-or-expect-error", "architecture_hygiene", "LOW", r"@ts-(?:ignore|nocheck)\b", "TypeScript suppression directive"),
            ("form-blur-only-mode", "ux_i18n", "MEDIUM", r"mode:\s*['\"]onBlur['\"]", "Form validates only onBlur (may keep submit locked while valid)"),
        ]:
            if rule == "middleware-no-store" and not any(k in lower for k in ("middleware", "proxy")):
                continue
            if rule == "in-memory-map-cache" and not re.search(r"ttl|cache|expires", text, re.I):
                continue
            for m in re.finditer(pat, text):
                add_hit(bucket, rule, pillar, sev, rel, line_at(text, m.start()), msg, max_hits)

    if "dto" in lower and is_code and not is_test and re.search(r"\b(?:perPage|limit)\b\s*\??:", text) and "@Max(" not in text:
        m = re.search(r"\b(?:perPage|limit)\b\s*\??:", text)
        add_hit(bucket, "uncapped-pagination-dto", "database_backend", "HIGH", rel, line_at(text, m.start()) if m else 1, "Pagination DTO field lacks @Max() bound", max_hits)

    if rel.endswith("migration.sql") and re.search(r"\bCONCURRENTLY\b", text, re.I):
        m = re.search(r"\bCONCURRENTLY\b", text, re.I)
        add_hit(bucket, "prisma-concurrently-in-migration", "database_backend", "HIGH", rel, line_at(text, m.start()) if m else 1, "CONCURRENTLY inside migration.sql fails under Prisma transactions", max_hits)

    if ".github/workflows/" in lower and rel.endswith((".yml", ".yaml")) and "pull_request_target" in text:
        m = re.search(r"\bpull_request_target\b", text)
        add_hit(bucket, "gha-pull-request-target", "architecture_hygiene", "HIGH", rel, line_at(text, m.start()) if m else 1, "pull_request_target workflow needs strict fork checkout check", max_hits)

    if not is_test and rel.endswith((".ts", ".tsx", ".js", ".jsx", ".json")):
        for m in re.finditer(r"(?:placeholder@example\.com|lorem\s+ipsum|Administration\s+Panel)", text, re.I):
            add_hit(bucket, "placeholder-or-lorem-leak", "ux_i18n", "LOW", rel, line_at(text, m.start()), f"Suspicious placeholder/template literal: {m.group(0)}", max_hits)

    return counts


def scan_repo(root: Path, god_lines: int, max_hits: int) -> dict[str, Any]:
    lang_counts: Counter[str] = Counter()
    total_files = total_loc = migrations = link_tags = direct_next_links = 0
    workflows: list[str] = []
    dockerfiles: list[str] = []
    god_files: list[dict[str, Any]] = []
    findings: dict[str, list[dict[str, Any]]] = {}

    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_path = path.relative_to(root)
        if is_ignored(rel_path):
            continue
        rel = rel_path.as_posix()
        if rel.startswith(".github/workflows/") and rel.endswith((".yml", ".yaml")):
            workflows.append(rel)
        if rel_path.name.startswith("Dockerfile"):
            dockerfiles.append(rel)
        if rel.endswith("migration.sql"):
            migrations += 1
        if not is_text_source(path) or path.stat().st_size > MAX_BYTES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        total_files += 1
        loc = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
        total_loc += loc
        ext = path.suffix.lower() or path.name
        lang_counts[ext] += 1

        if path.suffix.lower() in SOURCE_EXTS and path.suffix.lower() != ".sql" and not TEST_RE.search(f"/{rel.lower()}") and loc > god_lines:
            god_files.append({"file": rel, "lines": loc})

        counts = scan_patterns(rel, text, findings, max_hits)
        link_tags += counts["link_tags"]
        direct_next_links += counts["direct_next_link"]

    god_files.sort(key=lambda item: (-item["lines"], item["file"]))
    ordered_findings = {k: v for k, v in sorted(findings.items()) if v}
    return {
        "target": str(root),
        "stack": detect_stack(root),
        "inventory": {
            "files_scanned": total_files,
            "total_loc": total_loc,
            "top_extensions": dict(lang_counts.most_common(8)),
            "workflows": workflows,
            "dockerfiles": dockerfiles,
            "sql_migrations": migrations,
            "jsx_link_tags": link_tags,
            "direct_next_link_files": direct_next_links,
        },
        "god_files": god_files[:20],
        "findings": ordered_findings,
        "finding_rule_count": len(ordered_findings),
        "finding_hit_count": sum(len(v) for v in ordered_findings.values()),
    }


def render_markdown(report: dict[str, Any], god_lines: int) -> str:
    inv = report["inventory"]
    lines = [
        f"# op-audit Static Quickscan — `{Path(report['target']).name or report['target']}`",
        "",
        f"- **Detected Stack:** {', '.join(report['stack']) or 'Unknown'}",
        f"- **Scanned Source/Config Files:** `{inv['files_scanned']}` (`{inv['total_loc']:,}` LOC)",
        f"- **CI Workflows / Dockerfiles / SQL Migrations:** `{len(inv['workflows'])}` / `{len(inv['dockerfiles'])}` / `{inv['sql_migrations']}`",
        f"- **Link Density:** `{inv['jsx_link_tags']}` `<Link>` tags (`{inv['direct_next_link_files']}` files importing `next/link` directly)",
        f"- **God-Files (`>{god_lines}` LOC):** `{len(report['god_files'])}`",
        "",
    ]
    if report["god_files"]:
        lines.extend(["## Top God-Files (Non-Test)", "| File | Lines |", "|---|---:|"])
        lines.extend(f"| `{g['file']}` | {g['lines']} |" for g in report["god_files"])
        lines.append("")
    lines.extend(["## Static Hotspot Findings", "| Severity | Rule | Location | Detail |", "|---|---|---|---|"])
    any_hit = False
    for rule, hits in report["findings"].items():
        for h in hits:
            any_hit = True
            lines.append(f"| {h['severity']} | `{rule}` | `{h['file']}:{h['line']}` | {h['detail']} |")
    if not any_hit:
        lines.append("| INFO | `none` | — | No static hotspot patterns matched |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-dependency static takeover quickscan.")
    parser.add_argument("target", type=Path, help="Repository or workspace root to scan")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--max-hits", type=int, default=10, help="Max findings recorded per rule")
    parser.add_argument("--god-lines", type=int, default=400, help="LOC threshold for God-files")
    args = parser.parse_args(argv)

    root = args.target.expanduser().resolve()
    if not root.is_dir():
        print(f"Error: target directory not found: {root}", file=sys.stderr)
        return 1

    report = scan_repo(root, god_lines=max(1, args.god_lines), max_hits=max(1, args.max_hits))
    print(json.dumps(report, indent=2) if args.format == "json" else render_markdown(report, args.god_lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
