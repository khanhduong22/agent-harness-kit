# Pillar 7: Weighted 0–100 Health Scorecard & Report Template

Use this rubric and template to deliver an objective, board-ready project takeover dossier (Modes A/B/C).

---

## 1. Weighted Health Scorecard Rubric (`100 pts` total)

| Pillar | Weight | Scoring Deductions Guide |
| :--- | :---: | :--- |
| **1. Security, Auth & RBAC** | **30** | `-10` per Critical unauthenticated admin/token bypass or RCE/SSRF; `-5` per High PII/draft leak, ID enumeration, or role fallback; `-2` per Medium hardening gap. |
| **2. Database, Queries & Caching** | **20** | `-6` per unbounded hot sequential scan or missing critical index; `-4` per uncapped pagination/N+1 cascade; `-3` per broken cache invalidation / `pg_trgm` env drift; `-2` per dead/redundant `idx_scan=0` index bloat group. |
| **3. Edge CDN, DNS & Frontend Perf** | **15** | `-5` per global CDN cache killer (`Set-Cookie`/`no-store` in middleware) or viewport RSC prefetch storm; `-3` per uncached canonical redirects or eager orphan uploads; `-2` per DNS orphan or flexible SSL posture. |
| **4. Architecture & Modularity** | **15** | `-4` per unguarded cross-service contract drift or broken CMS RBAC parity; `-3` per cluster of `>600`-line God-files / dead public endpoints; `-2` per empty catch / `@ts-ignore` sprawl. |
| **5. CI/CD, Infra & Operations** | **10** | `-4` per `pull_request_target` injection or manual SSH deploy dependency; `-3` per missing healthcheck / unverified backup or unbounded log/analytics retention. |
| **6. UX, Forms, i18n & Comms** | **10** | `-3` per broken auth/signup flow (blur lock, unactionable 401, spammy/CMS-leaking verify email); `-2` per dead fake UI widgets, mixed EN/VI API errors, or placeholder leaks. |

**Grade Scale**: `A (90–100)` Production-Grade · `B (75–89)` Solid w/ Targeted Risks · `C (60–74)` Moderate Tech Debt · `D (40–59)` High-Risk Handover · `F (<40)` Critical Remediation Required Before Traffic.

---

## 2. Executive Takeover Dossier & Rebuttal Template

```markdown
# Technical Due-Diligence & Audit Report — <Project Name>

> **Date:** YYYY-MM-DD | **Mode:** Takeover Audit / Remediation / Rebuttal
> **Repos Audited:** `<web>`, `<api>`, `<cms>`, `<data>`
> **Overall Health Score:** **<XX> / 100 (Grade <A-F>)** *(Baseline -> Post-Fix `<YY> / 100` if Mode B)*

## 1. System & Stack Fingerprint
| Service / Repo | Framework & Runtime | Database / Cache | Auth / Edge / CI | Quickscan LOC & God-Files (>400L) |
|---|---|---|---|---|

## 2. 0–100 Weighted Health Scorecard
| Pillar | Weight | Baseline Score | Post-Fix Score | Key Drivers |
|---|---:|---:|---:|---|

## 3. Verified Findings Matrix (5-Element Proof)
| # | Severity | Pillar | File / Endpoint | Trigger Path & Impact | Verification Status | Root-Cause Fix / Ticket |
|---|---|---|---|---|---|---|

## 4. Technical Rebuttal & False-Positive Analysis *(Modes A/B/C)*
| External Claim / Quickscan Item | Classification | Live Evidence (`idx_scan`, `EXPLAIN`, HTTP, DNS, Code) | Engineering Verdict & Trade-Off |
|---|---|---|---|
*(Classifications: `CONFIRMED` | `PARTIALLY_TRUE` | `NEEDS_LIVE_CHECK` | `REBUTTED_FALSE_POSITIVE`)*

## 5. Verification & Live Smoke Evidence *(if Mode B)*
- Unit / Integration / Build / Typecheck / Lint output counts
- Live HTTP header & endpoint smoke checks (`404`, `400`, `308`, `CSP`, zero `Set-Cookie`)

## 6. Prioritized Action Roadmap & Residual Risks
- **Day 1 (P0 — Immediate Containment):** Unauthenticated admin endpoints, token/secret bypasses, SSRF, PII/2FA leaks, plaintext SSL.
- **Week 1 (P1 — Perf, Edge & DB Safety):** Middleware cache killers, link prefetch, pagination caps, verified index migrations + Prod `CREATE EXTENSION` / `CONCURRENTLY` runbook, DNS orphans.
- **Month 1 (P2 — Architecture & UX Polish):** God-file decomposition (`<400` lines), ID UUID standardization, form UX, branded transactional email templates, retention policies.
```
