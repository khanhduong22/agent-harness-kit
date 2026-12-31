---
name: op-audit
description: "Triggers on '/op-audit', '/project-audit', 'audit dự án', 'tiếp nhận dự án', 'project takeover', 'due diligence', 'onboarding audit', or 'codebase health audit'. End-to-end 6-pillar technical due-diligence and project takeover audit suite with deterministic static quickscan, live PostgreSQL index evidence gate, 0-100 health scorecard, rebuttal matrix, and optional parallel remediation swarm."
---

# Project Takeover & 6-Pillar Technical Audit Suite (`/op-audit` / `/project-audit`)

Execute a comprehensive, evidence-first engineering due-diligence and remediation workflow whenever taking over an unfamiliar repository, auditing a multi-service monorepo, or validating an external audit report.

```mermaid
flowchart LR
    P0["Phase 0: Stack Fingerprint &<br/>Deterministic Quickscan"] --> P1["Phase 1: 6-Pillar Parallel<br/>Read-Only Audit"]
    P1 --> P2["Phase 2: Live Evidence &<br/>Rebuttal Gate"]
    P2 --> P3["Phase 3: 0-100 Scorecard,<br/>Report & Optional Remediation"]
```

---

## Execution Modes

| Mode | Trigger | Behavior & Guardrails |
| :--- | :--- | :--- |
| **Mode A — Takeover Audit (Default)** | `/op-audit`, `/project-audit`, *"audit dự án"*, *"tiếp nhận dự án"* | Strictly **read-only**. Produces stack card, weighted `0–100` scorecard, 5-element verified findings, live DB/Edge evidence, and Day-1 / Week-1 / Month-1 roadmap. |
| **Mode B — Audit + Ticket + Fix Loop** | `/op-audit fix`, `/goal /op-audit` | Runs Mode A first, asks confirmation (`ask_question`) for escalation gates (schema migrations, breaking ID/API contracts, auth/RBAC edits, `git push`), decomposes into tickets (`github-task-breakdown` + `est-point`), dispatches disjoint fixers + read-only verifier, ships 1-commit PRs, monitors CI, and runs live smoke tests. |
| **Mode C — External Report Rebuttal** | `/op-audit verify <doc|thread>` | Cross-examines every third-party claim against exact code callers, live `pg_stat_user_indexes`, `EXPLAIN (ANALYZE, BUFFERS)`, DNS, and HTTP headers -> classifies each as `CONFIRMED`, `PARTIALLY_TRUE`, `NEEDS_LIVE_CHECK`, or `REBUTTED_FALSE_POSITIVE`. |

---

## Phase 0: Stack Fingerprint & Deterministic Quickscan (Read-Only)

Run deterministic scanners before spawning agents so workers start with ground-truth hotspots instead of blindly grepping:

```bash
# 1. Codebase inventory, God-files (>400 LOC), and 5-pillar static hotspots
python3 ~/.gemini/config/skills/op-audit/scripts/quickscan.py <repo-or-workspace-path> --max-hits 10

# 2. Machine-readable JSON output for multi-repo aggregation
python3 ~/.gemini/config/skills/op-audit/scripts/quickscan.py <repo-or-workspace-path> --format json --max-hits 20 > /tmp/op-audit-quickscan.json

# 3. Live PostgreSQL read-only audit (run via read-only Postgres MCP or psql)
# See ~/.gemini/config/skills/op-audit/scripts/pg_audit.sql

# 4. Live Edge/CDN, CSP, and redirect header probe (use a normal browser User-Agent)
curl -sI -A "Mozilla/5.0" "https://<app-host>/"
curl -sI -A "Mozilla/5.0" "https://<app-host>/vi"
```

Capture also:
- Git status, recent commits (`git log -n 10 --oneline`), active branches, open PRs, and lockfile / CI workflow inventory.
- Live DNS records (`CNAME`, `A`, `TXT`) if Cloudflare/DNS read tools are available.

---

## Phase 1: 6-Pillar Parallel Read-Only Audit

Split the audit across disjoint read-only domains in parallel:
- **Antigravity `/swarm`**: Load `swarm_pane` to maintain `.system_generated/swarm/plan.json`, add `monitor` when `swarm_monitor` is installed, omit `model` so workers inherit your model, use `workspace: "inherit"`, and output `open_board` on creation.
- **Claude Code / Codex fallback**: Dispatch these read-only personas concurrently via `subagent-worktree-orchestrator`.

| Worker (`<= 24` chars) | Pillar & Weight | Playbook Reference | Cross-Linked Deep Specialist Skill |
| :--- | :--- | :--- | :--- |
| **`aud-security`** | **1. Security, Auth & RBAC (`30 pts`)** | [`references/01-security-auth-rbac.md`](references/01-security-auth-rbac.md) | [`security-and-hardening`](../security-and-hardening/SKILL.md) |
| **`aud-db-perf`** | **2. Database, Queries & Caching (`20 pts`)** | [`references/03-database-indexing-queries.md`](references/03-database-indexing-queries.md) | [`backend-performance-optimization`](../backend-performance-optimization/SKILL.md) |
| **`aud-edge-fe`** | **3. Edge CDN, DNS & Frontend CWV (`15 pts`)** | [`references/02-edge-cache-dns-frontend.md`](references/02-edge-cache-dns-frontend.md) | [`frontend-performance-lighthouse`](../frontend-performance-lighthouse/SKILL.md) & [`infra-performance-optimization`](../infra-performance-optimization/SKILL.md) |
| **`aud-arch-ops`** | **4–5. Architecture, Modularity & CI/Ops (`15 + 10 pts`)** | [`references/04-architecture-modularity-ops.md`](references/04-architecture-modularity-ops.md) | [`references/deep-modules-and-domain-modeling.md`](references/deep-modules-and-domain-modeling.md) & `guard-code-quality.sh` hook |
| **`aud-ux-comms`** | **6. UX, Forms, i18n & Transactional Emails (`10 pts`)** | [`references/05-ux-forms-i18n-comms.md`](references/05-ux-forms-i18n-comms.md) | [`frontend-ui-engineering`](../frontend-ui-engineering/SKILL.md) ([interface-review](../frontend-ui-engineering/references/interface-review/GUIDE.md)) |
| **`aud-verifier`** | **Evidence Gate & Cross-Check** | [`references/06-report-rebuttal-template.md`](references/06-report-rebuttal-template.md) | Read-only challenger verifying 5-element proof on every finding |

---

## Phase 2: Non-Negotiable Anti-Slop Audit Rules

1. **Sibling-Controller & Sibling-Route Sweep**: Whenever one admin controller, middleware matcher, or BFF proxy route misses an auth/RBAC check, inspect **100%** of sibling controllers/routes in the same repo.
2. **Zero Static-Only Index Drops**: Never recommend dropping a database index from schema text alone. Always verify `pg_stat_database.stats_reset`, `idx_scan`, `pg_get_indexdef` leading column order (never assume `uq(col_b, col_a)` covers `col_a`), and `ON CONFLICT` / `@unique` upsert constraints (`scripts/pg_audit.sql`).
3. **Dead Code = Delete, Don't Harden**: Trace callers (`git grep`) before patching a vulnerable route (e.g., SSRF proxy, legacy endpoint). If caller count is zero, recommend deletion over defensive wrapping.
4. **Cross-Service Caller & Dual-Read Trace**: Trace CMS webhooks, BFF proxies, background workers, and frontend consumers before adding guards or changing ID types (e.g., service-to-service admin tokens without `user.id`, or sibling `:targetUserId` `ParseIntPipe` routes after introducing UUID `publicId`).
5. **5-Element Proof Standard**: Every reported finding MUST cite:
   - Exact `file:line` or live resource path
   - Concrete trigger/request path (`HTTP method + path + payload` or query)
   - Verified blast radius / impact
   - Live/static proof status (`CONFIRMED` vs `NEEDS_LIVE_CHECK` vs `REBUTTED_FALSE_POSITIVE`)
   - Smallest root-cause remediation

---

## Phase 3: Scorecard, Rebuttal Report & Optional Remediation

1. Score all 6 pillars using the weighted **0–100 Health Scorecard** in [`references/06-report-rebuttal-template.md`](references/06-report-rebuttal-template.md) (`A: 90–100`, `B: 75–89`, `C: 60–74`, `D: 40–59`, `F: <40`).
2. In **Mode A / Mode C**, output the executive takeover dossier + prioritized Day-1 / Week-1 / Month-1 roadmap without mutating code.
3. In **Mode B** (after explicit confirmation on escalation gates):
   - Group related findings into coherent Sprint leaf issues (`github-task-breakdown` + `est-point`), avoiding micro-fragmentation.
   - Apply fixes via disjoint authors, enforce `aud-verifier` / read-only verification (`test`, `tsc`, `lint`, `build`, security greps), ship 1 Conventional Commit per repo, watch CI/CD deployments to green `✓`, run live HTTP smoke probes, and update the final report with actual PR/run links.

---

## Bundled Scripts & Reference Playbooks

- [`scripts/quickscan.py`](scripts/quickscan.py) — Zero-dependency static takeover quickscan (stack fingerprint, `<400`-line God-file audit, 5-pillar pattern scanner).
- [`scripts/pg_audit.sql`](scripts/pg_audit.sql) — Read-only `SELECT` PostgreSQL diagnostic suite (stats reset, extensions, `idx_scan`, duplicate/prefix/unused index & missing FK detectors).
- [`references/01-security-auth-rbac.md`](references/01-security-auth-rbac.md) — Auth, RBAC, token fallbacks, PII leaks, UUID enumeration, SSRF, CSP, upload TOCTOU.
- [`references/02-edge-cache-dns-frontend.md`](references/02-edge-cache-dns-frontend.md) — Prefetch storms, `Set-Cookie` cache poisoning, `308` redirects, DNS orphans, CDN/SSR/upload timing.
- [`references/03-database-indexing-queries.md`](references/03-database-indexing-queries.md) — `idx_scan` rebuttal methodology, `pg_trgm`/`INCLUDE`/partial indexes, keyset cursor pagination, transactional `CONCURRENTLY` traps, Redis L2 vs `Map`.
- [`references/04-architecture-modularity-ops.md`](references/04-architecture-modularity-ops.md) — Monorepo boundaries, God-file modularity, CI/CD rollout gates, backup/sync verification, retention.
- [`references/05-ux-forms-i18n-comms.md`](references/05-ux-forms-i18n-comms.md) — Form blur/placeholder traps, plus-addressing email policy, fake UI cards, actionable 401/403 errors, branded verification emails.
- [`references/06-report-rebuttal-template.md`](references/06-report-rebuttal-template.md) — Weighted `0–100` scorecard rubric and executive dossier / rebuttal template.
