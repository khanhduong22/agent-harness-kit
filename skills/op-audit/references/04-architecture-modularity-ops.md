# Pillars 4 & 5: Architecture, Modularity & CI/CD Ops (`15 + 10 = 25 / 100 pts`)

Use this playbook when assessing long-term maintainability, cross-service boundaries, deployment safety, and operational readiness during project takeover. Pair with [`deep-modules-and-domain-modeling.md`](deep-modules-and-domain-modeling.md), [`unlazy-gates-and-ts-anti-slop.md`](unlazy-gates-and-ts-anti-slop.md), and the `guard-code-quality.sh` hook.

---

## 1. Monorepo Topology, Secrets & Lockfile Hygiene (`Architecture: 15 pts`)
- **Service Boundaries & Contracts**: Map each service's ownership (`web`, `api`, `cms`, `workers/crawlers`) and trace shared envelopes (`{ data, meta }`), auth token bridges, and internal loopback URLs (`INTERNAL_API_URL`) vs public domains.
- **Lockfile & Runtime Parity**: Verify exactly one authoritative lockfile per package (`bun.lock`, `pnpm-lock.yaml`, `package-lock.json`) and confirm CI uses frozen installs (`--frozen-lockfile` / `npm ci`).
- **Secret Hygiene**: Verify `.env*` gitignore rules, `git-crypt` / SOPS status, zero hardcoded credentials in source/tests, and clean `.env.example` parity.
- **Headless CMS Field & RBAC Parity (e.g., Strapi)**: Whenever schema fields are added/modified, verify view layouts (`core_store_settings`), i18n labels, AND role permissions (`admin_permissions` for `editor` / non-superadmin roles) exist.

## 2. Codebase Modularity & Dead Code Audit
- **God-File Ceiling (`> 400 lines`)**: Run `quickscan.py` to rank top non-test source files by LOC. Flag files `> 400 lines` (critical `> 800 lines`) mixing transport routing, validation, DB queries, and UI rendering.
- **Dead Route & Fallback Audit**:
  - Before refactoring suspicious helpers/API routes, grep callers across all sibling repos (`git grep -n "<route-or-symbol>"`).
  - Delete orphaned API endpoints, unused SSR fallback blocks, and stale feature flags instead of wrapping them in complexity.
- **Banned Shortcut Audit**: Check for empty `catch {}` blocks, `@ts-ignore` / `@ts-nocheck`, unchecked `any` on trust boundaries, and `Math.random()` in security/token code.

## 3. CI/CD Rollout & Git Hygiene (`CI/CD & Ops: 10 pts`)
- **Workflow Triggers & Push Safety**:
  - Check `.github/workflows/*.yml`: verify whether `deploy-dev` triggers on **merged PRs** (`pull_request: types: [closed]` + `merged == true`) vs direct pushes, and watch for `pull_request_target` untrusted PR checkout or `${{ github.event.* }}` shell injection!
  - Verify pre-commit / pre-push hooks (e.g., branch-prefix regexes like `feature/`, `bugfix/`, `hotfix/`) so automation does not stall unexpectedly.
- **Zero-Downtime Rollout & Healthchecks**:
  - Confirm blue/green or rolling container swaps poll real health endpoints (`/api/health`, `/admin/`) before retiring old instances and avoid manual `ssh ... docker compose build/up` deploys.
  - Check that synthetic/OTel healthcheck headers bypass edge caching rules (`x-health-check`).
- **Data Sync & Backup Policy**:
  - Verify whether `dev` and `staging` sync market/reference snapshots from `prod` rather than running live crawlers (preventing false alerts on dev crawler rate limits).
  - Verify automated backup verification workflows and retention/partition policies on append-only telemetry/analytics tables (`web_analytics_sessions`, logs, snapshots).
- **Graceful Shutdown & Container Limits**: Check `SIGTERM` hooks closing HTTP servers, Redis TCP clients, and DB pools; confirm Docker memory limits and log rotation (`max-size`, `max-file`) are configured.
