# Project Pack: Index Platform (Workspace)

## 1. Monorepo Ecosystem, Ownership & Service Boundaries
- **Services**:
  - **`index-api` (Backend Core)**: NestJS, Prisma, PostgreSQL, Redis, Swagger, Newman E2E (`:3005`). Rules: `index-api/.agents/AGENTS.md`.
  - **`index-admin-cms` (Admin Platform)**: Strapi v5, custom plugins (`community`, `admin-user-role-guard`), React/Vite extensions (`:1337`/`:1338`). Rules: `index-admin-cms/.agents/AGENTS.md`.
  - **`index-data` (Data Ingestion & Crawlers)**: Node/Bun crawlers & market pipelines (crypto/stock/news) -> `index-admin-cms` & `index-api`. Rules: `index-data/.agents/AGENTS.md`.
  - **`index-ai` (AI & Search)**: NestJS instrument search, AI sentiment, vector embeddings (PG + Meilisearch + Qdrant). Rules: `index-ai/AGENTS.md`.
  - **`index-web` (Client Web App)**: Next.js App Router (`:3000`). Rules: `index-web/AGENTS.md`.
  - **`index-signoz` (Observability)**: OpenTelemetry Collector & ClickHouse. Rules: `index-signoz/.agents/AGENTS.md`.
- **Cross-Service Data Contracts**: Keep API envelopes (`{ data, meta }`) and `parseApiResponseEnvelope` synchronized across `index-api`, `index-admin-cms`, `index-data`, and `index-web`.
- **Mozyfin Market Data Normalization Invariants (`index-web` / `mozyfin-financial-api` skill)**:
  - **Index Tickers MUST Have `.VN`**: Every call to Mozyfin `/api/v2/market/market-index/{ticker}/ohlcv` MUST append `.VN` (`VNINDEX.VN`, `VN30.VN`, `HNX.VN`, `UPCOM.VN`, `VN100.VN`, `HNX30.VN`). Omitting `.VN` returns `200 OK` with empty arrays `{"c":[]}` and triggers stale fallback flashes on client hydration.
  - **Stock Batch OHLCV & `change_percent`**: Always append `.VN` to stock symbols in `/api/v2/market/exchange/entity/ohlcv/batch`, compute/verify `changePercent` against `change_value / (current_price - change_value) * 100` (since Mozyfin `change_percent` is a decimal ratio `0.0901` = `9.01%`), and never overwrite live SSR quotes with stale `localStorage` cache on mount.
- **Developer Ownership Policy**:
  - **Writable (Full-Stack)**: `index-web`, `index-api`, `index-admin-cms`, and `index-data`.
  - **Issue-Repo vs. True Service Owner**: Even if an issue is filed under `index-web`, any DB query, bulk aggregation, or static generation (sitemaps, feeds, cache warming) MUST be implemented in `index-admin-cms` or `index-api`. `index-web` only calls lightweight backend HTTP endpoints.
  - **`index-web` Development & E2E Policy**: You are authorized to implement UI features, fix bugs, resolve conflicts, run `index-web` locally (`bun dev` on `:3000`), and run Playwright E2E video tests (`--video=on`) against it.
- **Deployment Topology**:
  - **`app_pro` (`[app_pro]` runner)**: Nginx, shared `/www/wwwroot/sitemaps`, `index-admin-cms` Blue/Green (`:1337`/`:1338` + Redis), `index-web` Caddy Blue/Green (`:3106->:3000` + Redis), `index-api` (`:3005`).
  - **`data_pro` (`[data_pro]` runner)**: `index-admin-cms` PostgreSQL (`:5432`, pgBackRest -> Backblaze B2) and `index-data` crawlers.
  - **Dev/Staging (`[self-hosted-stg]` runner)**: Co-located Dev/Staging containers + Nginx.
- **Cloudflare Edge Cache & URL Rewrite Topology (Prod Read-Only Reference)**:
  - **CDN-Only Caching / Zero Browser Cache (MANDATORY)**: Across ALL Index Platform Cloudflare zones (`index.vn`, `indexapi.net`, `greenbull.dev`, `indexcdn.com` — including HTML, APIs, AND static/asset CDN domains), ALWAYS keep `Browser TTL: Bypass` (`0s` browser cache). Never propose switching Browser TTL to `Respect origin` or enabling browser caching; 100% of caching MUST live on Cloudflare Edge CDN + origin shared Redis so a single Cloudflare purge clears stale responses immediately for all users.
  - **2-Rule Origin-Driven Cloudflare Architecture**: Target every zone at **2 active Cache Rules**: (1) `Origin-Driven CDN Cache` (`bypass_by_default`, `status_code_ttl 201–599 -> -1 Bypass`, `browser_ttl: bypass`, TTLs managed exclusively in `index-web/src/lib/cache/cache-policy.ts`, `cdn-headers.ts`, and `index-api/src/shared/cache/cdn-cache-policy.ts`) and (2) `Unified Safety Bypass` (LAST — `x-health-check`, auth/SSO, session cookies, private user APIs `/api/market/portfolio*`, exact `/api/market/watchlist`, `/api/market/price-alerts*`, `/api/chat/*`, `/api/cms*`, community/forum/account/preview, `_rsc`, `market=stocks|cryptocurrency`). Keep Caddy `lb_policy cookie` scoped strictly to `/socket.io*` so REST responses never emit `Set-Cookie: lb=...`.
  - **Operator Access Boundary**: Developer (`@khanhduong22`) holds **read-only** access to Prod Cloudflare & host Nginx; enforce cache-safety (`Cache-Control: private, no-store` on null/degraded payloads) and SSR internal routing (`INTERNAL_API_URL`) in `index-web` / `index-api` code rather than relying on ad-hoc Cloudflare edits. Note: Cloudflare evaluates rules first-to-last (**last matching rule wins**).
  - **`index.vn` (Free — Client Web App)**:
    - *Redirect*: `https://www.*` -> 301 root.
    - *URL Rewrite*: `Vary by RSC Header` MUST remain **Disabled** (`next@16.4.6+` `validateRSCRequestHeaders` returns `307` redirect loops if duplicate `&_rsc=1` is appended).
    - *Cache Rules*: Order 2 `Cache 6month for index.vn` (`Hostname equals index.vn` -> Eligible for cache, Custom Cache key, Edge TTL, `status_code_ttl >= 201 -> -1`); Order 3 `Cache 5min for index.vn/api` (`/api/*` -> Edge TTL 5m); Order 4 `bypass for API, Auth, Preview` (`/api/auth/*`, `/api/chat/*`, `_rsc`, preview -> Bypass cache); Order 5 `/cdn-cgi/scripts/*` cached; Order 6 `<OTEL_HEALTHCHECK_HEADER>` bypassed; Order 7 `Cache 15m for sitemap.xml` (`*sitemap.xml*` -> Edge TTL 15m). **Gotcha**: Any new `/api/*` BFF route on `index.vn` is cached 5m at Edge across users unless matched by Order 4 or returning `>= 201` / `Cache-Control: private, no-store`.
  - **`indexapi.net` (Free — Backend Core API)**:
    - *Cache Rules*: Order 1 `Cache 1min` (`r"/api/v1/cryptos"`, `r"/api/v1/stocks"` — exact collection paths, no trailing `*`); Order 2 `Cache 5min` (`/api/v1/search`, `/api/v1/stocks/market-indices`, `/api/v1/stocks/ohlc-history`, `/api/v1/stocks/search`, `/api/v1/stocks/symbol/chart`, `/api/v1/cryptos/historical`, `/api/v1/cryptos/quotes`); Order 3 `Cache 1h` (`/api/v1/calendar/*`); Order 4 **`Cache 6h` (`18000s / 5h` live)** (`/api/v1/stocks/company`, `/api/v1/stocks/countries`, `/api/v1/stocks/exchanges/by-country`, `/api/v1/stocks/icb-codes`, `/api/v1/stocks/index-components`, `/api/v1/stocks/symbol/technical-analysis`); Order 5 `<OTEL_HEALTHCHECK_HEADER>` bypassed. **CRITICAL GOTCHA**: Both `/api/v1/stocks/company*` (`company/overview`, `ownership`, `profile`, `history-split`) and `/api/v1/stocks/symbol/technical-analysis` sit on a **5h/6h Edge TTL**, and `/api/v1/stocks/ohlc-history` sits on a **5-minute Edge TTL** (`Cache 1min` matches exact `/api/v1/cryptos` and `/api/v1/stocks` only) — NEVER return `200 OK { data: null }` on transient DB/upstream misses without `Cache-Control: private, no-store`, and keep `index-web` SSR on `INTERNAL_API_URL` loopback (`http://host.docker.internal:3000`) to bypass Edge TTL overrides. See `docs/system-design/cloudflare-edge-cache-rules.md` for exact Wirefilter expressions and debugging pitfalls.
  - **`indexcms.com` (Free — Strapi CMS)**: `Cache 5min` is **Disabled**; `Bypass cache for everything` is **Active** (CMS caching lives in Strapi Redis REST cache `:1337`/`:1338`).
  - **`indexcdn.com` (Pro — Backblaze B2 Asset Rewrites)**: `images-dev.indexcdn.com` -> `/file/index-dev/images*` (or `/file/index-dev/community*`); `images.indexcdn.com` -> `/file/assets-index-prod/images*` (or `/file/assets-index-prod/community*`); `sparklines.indexcdn.com` -> `/file/assets-index-prod/sparklines*`; `icons.indexcdn.com` & `icon-beta.indexcdn.com` -> `/file/assets-index-prod/icons*`.

## 2. OpenSpec & Single-Commit PR Protocol
- **Service-Scoped OpenSpec**: Store active changes in `<service-repo>/openspec/changes/<change-name>/{proposal.md,design.md,tasks.md,specs/<cap>/spec.md}` and specs in `<service-repo>/openspec/specs/<cap>/spec.md` using strict Gherkin (`GIVEN`/`WHEN`/`THEN`/`AND`).
- **No Shipping Steps in `tasks.md`**: `tasks.md` contains code, test, and verification tasks only.
- **1-Commit `/ship` Flow**:
  1. Complete code, tests, and Postman updates.
  2. Run `openspec archive <change-name> -y` BEFORE committing (`--skip-specs` only if no spec deltas).
  3. Checkout `feature/<name>`, `bugfix/<name>`, or `hotfix/<name>`, stage files explicitly, and create **EXACTLY 1 Start-Case Conventional Commit** (`git commit -m "Feat: ..."`).
  4. Verify `git log origin/develop..HEAD --oneline` has 1 commit (if >1, `git reset --soft origin/develop` and re-commit).
  5. Push (`git push -u origin <branch>`) and create PR (`env -u GITHUB_TOKEN gh pr create`).

## 3. MCP Tooling & Codebase Intelligence
- **`codebase-memory-mcp`**: Before modifying shared functions/endpoints (mandatory for breaking changes), trace callers via `get_architecture`, `search_graph`, and `trace_path(direction="inward")`, plus `grep_search` for configs/specs.
- **`postgres` & `redis` (`kido-mcp`)**: Inspect live DB schemas, query plans, and Redis state.
- **`cloudflare` & `ops` (`kido-mcp`)**: Query live Cloudflare zone rulesets, settings, DNS, and API docs read-only via official `https://mcp.cloudflare.com/mcp` (`cloudflare__search`, `cloudflare__execute`, `cloudflare__docs`, `cloudflare__whoami`) and inspect remote server/container health via `ops__*`.
- **`chrome-devtools-mcp` & `framefit` (`figma`)**: Verify live DOM/console and compare against Figma node specs.

## 4. Figma Links, Slack Handover & Closed-Loop E2E Video Gate
- **Clickable Figma URLs**: Always format Figma nodes as clickable links (`[Figma Node 12077:253458](https://www.figma.com/design/...-id=12077-253458)`) and include an updated file tree in every PR description.
- **Slack Handover (`.agents/scripts/notify-slack.sh` ONLY)**:
  - Must include clickable PR link, test/tsc status, and touched files.
  - Uses `SLACK_WEBHOOK_URL` from `~/.config/agent-harness/secrets.env` ONLY. **NEVER** grep or curl webhook URLs from `.github/workflows/*.yml` or repo `.env` files (company channels).
- **Closed-Loop E2E Video Gate (`playwright-e2e-testing` skill)**:
  - Mandatory recorded Playwright E2E (`--video=on`) with `showStepBanner` + `showSummaryModal` for all `index-admin-cms` changes and any `index-api` change affecting `index-web` UI.
  - **Downstream Sinks (Never stop at internal toast)**:
    1. *Email/SMTP*: Navigate to Mailpit (`http://localhost:8025`), open the email, and verify HTML body & action link.
    2. *In-App Notifications*: Log into the recipient account on `index-web` (`http://localhost:3000`), verify red badge count on `NotificationBell`, open dropdown, and click to verify unread decrement.
    3. *Public Moderation*: Verify hidden/deleted/locked content is excluded on `index-web` (`/vi/cong-dong`).

## 5. Strapi Content-Type Field & RBAC Permission Gate (`index-admin-cms`)
Adding a field to `schema.json` and `strapi_core_store_settings` does NOT grant permissions to existing Strapi roles (`editor` / `editor-in-chief`) in `admin_permissions` (`properties.fields`). Whenever adding/modifying Strapi fields, execute all 5 steps:
1. **Schema**: Add attribute to `src/api/<name>/content-types/<name>/schema.json`.
2. **View Layout**: Add field to `strapi_core_store_settings` via Knex migration.
3. **Translations**: Add labels in `src/admin/extensions/translations/{vi,en}.json`.
4. **RBAC Backfill (CRITICAL)**: Grant `create`/`read`/`update` in `admin_permissions` (`properties.fields`) for `editor` and `editor-in-chief` via Knex migration or `src/plugins/admin-user-role-guard/`.
5. **Non-SuperAdmin Verification**: Test with an `editor` account/token (never Super Admin alone) to prove field visibility and mutation.

## 6. Deterministic Morning Pre-Flight, Zero `(no issue)` Gate & Scope Saturation
- **Standard Working Day Cap (Morning Standup Planning Only)**: Target `<= 1.0 Pt/day` (`0.9 - 1.0 Pt`) standard planned work per session. This cap applies strictly to morning pre-flight planning and the Daily Report.
- **Uncapped Actual Execution & Ad-Hoc Hotfixes**: Urgent production bugs, regressions, or ad-hoc hotfixes executed throughout the day are evaluated at their true standalone engineering weight (`Point Est` and `Point Act`) via `est-point` without being artificially squeezed by the 1.0 Pt planning ceiling. Total actual delivered points (`Point Act`) for the day can naturally exceed 1.0 Pt (e.g. 1.2 - 1.5+ Pt).
- **Zero `(no issue)` Pre-Report Backfill Gate (MANDATORY)**: Every merged PR from the prior workday MUST be linked to a closed GitHub issue with native `IssueType`, active `Sprint`, `Status = Done`, `Point Est`, and `Point Act` populated via `est-point` + `github-task-breakdown` BEFORE showing the Daily Report. Never show a Daily Report containing `(no issue)` or non-Epic `0.0 Pt` rows. The gate keys off `untrackedMergedPrs` in the `morning-preflight.py` output: whenever it is non-empty, backfill the missing issues, update PR bodies (`Closes #<num>`), re-run with `--skip-brain`, and only then build the report from the regenerated file.
- **Daily Report Is Text in Chat (Slack Table DM Off)**: Show the report in chat as copy-friendly markdown (never inside a code fence, so links survive pasting into Slack), one block per day, built from `daily-<project>/reports/<date>.slack.txt`: `Ngày DD/MM`, then `:date: Hôm qua` (same label on Mondays) and `:dart: Hôm nay`, each row `Pts: X.XX | Ticket: <full title> [#N or repo#N](url) | PRs: <value exactly as in the file: links, WIP, Done or an Audit label>`. The Slack Block Kit table DM has been off by default since 2026-12-08 and is opt-in (`--slack-dm`) for an explicit user request only: never add that flag or run `send-daily-report-slack.py` on your own to "deliver" the report.
- **Slack Delivery Resilience (Requested DM Only)**: `send-daily-report-slack.py` automatically falls back to `SLACK_WEBHOOK_URL` (`Tech Pulse Notifications` DM) if `SLACK_BOT_TOKEN` fails (e.g. `account_inactive` / `token_revoked`).
- **Scope Saturation Gate Before Reporting**: If planned points `< 0.9 Pt` (or `0 Pt`), the sidecar MUST automatically query upcoming sprint (`Sprint N+1`) and backlog candidates in `Ready` or `In progress` assigned to `@khanhduong22`, or inspect `#index-dev` chat history, to saturate scope up to `0.9 - 1.0 Pt` before showing the Daily Report, adding those candidates as extra `Hôm nay` rows (real assigned issues only, never under `Hôm qua`). Never show an empty or under-saturated report; check `plannedPoints` yourself, because the pre-flight only holds back on `0 Pt` when the DM was requested.
