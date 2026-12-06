# Pillar 3: Database Indexing, Query Plans & Caching (`20 / 100 pts`)

Use this playbook to verify database schema hygiene, audit index proposals, eliminate N+1/offset traps, and harden server caches. Pair with [`backend-performance-optimization`](../../backend-performance-optimization/SKILL.md) and [`query-performance-benchmark`](../../query-performance-benchmark/SKILL.md).

---

## 1. Cardinal Empirical Gate (NEVER Drop Indexes Blindly)

Before recommending or dropping **any** index from static reading:
1. **Check `stats_reset`** (`pg_stat_database.stats_reset`): Confirm stats cover a meaningful production window.
2. **Inspect lifetime `idx_scan` AND `pg_get_indexdef`** (`scripts/pg_audit.sql`):
   - **High-scan false positives**: Never drop any index with `idx_scan > 0` without proving an alternative index already covers all its queries in production `EXPLAIN`.
   - **Column-order trap**: A unique index `(exchange_id, symbol)` does **NOT** cover queries filtering on `symbol` alone! Always verify exact **leading columns** via `pg_get_indexdef`.
3. **Trace `ON CONFLICT` & ORM Unique Lookups**:
   - Even if `idx_scan = 0`, a `UNIQUE` index (`pg_constraint` or unique `pg_index`) may back `INSERT ... ON CONFLICT (col1, col2) DO UPDATE` upserts or Prisma `findUnique({ where: { col1_col2: ... } })`. Grep `ON CONFLICT` and ORM `where:` across **all** services/crawlers before touching any unique constraint!

## 2. Systematic Index Audit Rubric (`A1–A3` Drops & `B1–B7` Additions)

| Category | Pattern | Gate & Action |
| :--- | :--- | :--- |
| **`A1` Exact Duplicate** | Two non-constraint indexes with identical table, columns, opclasses, and partial predicate; or redundant B-Tree on a column that is already `PRIMARY KEY` / single-col `UNIQUE`. | Drop only after confirming `idx_scan = 0` and verifying zero `pg_constraint` / `ON CONFLICT` dependency. |
| **`A2` Strict Left Prefix** | Non-unique index `(a)` when an active index `(a, b, ...)` has identical leading column(s), sort order, and non-stricter `WHERE` predicate. | Verify exact `pg_get_indexdef` match; drop only when `idx_scan = 0` (or verify replacement hits first). |
| **`A3` Low-Selectivity / Unused B-Tree** | Single-column B-Tree on booleans/enums (`status`, `is_hidden`, `provider`), B-Tree on text columns queried via `ILIKE '%kw%'` or `UPPER(...) LIKE`, or stale fixed-threshold partial indexes. | **Strict rule**: Gate strictly on `idx_scan = 0`. Active soft-delete indexes (`deleted_at`, `is_pinned`) often have tens of thousands of scans—**keep them**! |
| **`B1` Text Search (`pg_trgm`)** | `contains` (`mode: 'insensitive'`), `ILIKE '%kw%'`, or `UPPER(col) LIKE '%kw%'` performing full sequential scans. | Create `GIN (col gin_trgm_ops)` matching the **exact expression**: `UPPER(col)` if queries wrap `UPPER()`, plain `col` for `ILIKE`. |
| **`B2` Covering Analytics Partial** | Append-only event/session tables filtered by `(tenant_id, started_at >= ...)` aggregating `user_id IS NOT NULL`. | Add `(group_id, started_at) INCLUDE (user_id) WHERE user_id IS NOT NULL` + retention/partitioning policy. |
| **`B3` Composite Notification/Inbox** | Inbox count/list filtering `(receiver_id, is_read)` ordered by `created_at DESC`. | Add `(receiver_id, is_read, created_at DESC)`. |
| **`B4` Case-Insensitive Exact Lookups** | ORM `equals` with `mode: 'insensitive'` (`LOWER()` / `ILIKE 'slug'`) ignoring standard B-Tree. | Add functional `LOWER(col)` indexes (`WHERE col IS NOT NULL`) or canonicalize lowercase at write time. |
| **`B5` Thread/Comment Partial Composite** | Comment threads filtering `(post_id, parent_id, is_hidden)` sorted by `created_at DESC` ignoring deleted rows. | Add `(post_id, parent_id, is_hidden, created_at DESC) WHERE deleted_at IS NULL`. |
| **`B6` Calendar/Time-Window Composites** | Event/calendar tables lacking indexes on the date columns queried in repositories. | Verify exact date columns in repository code first (`release_date`, `ex_eff_time`, etc.), then add `(date_col, language)`. |
| **`B7` Partial Queue/Alert Evaluation** | Active evaluation table where inactive/historical rows dominate over time. | Replace bulky composite index with `WHERE is_active = true` partial index. |

## 3. Transactional Migration `CONCURRENTLY` & Multi-Env Extension Traps
- **Prisma `CONCURRENTLY` crash**: Prisma executes `migration.sql` inside `BEGIN ... COMMIT`, which immediately fails on `CREATE INDEX CONCURRENTLY` or `DROP INDEX CONCURRENTLY`.
  - **Pattern**: Omit `CONCURRENTLY` inside Prisma `migration.sql` (use `IF EXISTS` / `IF NOT EXISTS`) AND generate a companion zero-lock DBA runbook (`docs/db-index-audit-runbook.sql`) using `CONCURRENTLY` outside transactions for Production rollout (`prisma migrate resolve --applied`).
- **`pg_extension` environment drift**: Check `pg_extension` on **every** database (`dev_api`, `prod_api`, `prod_api_data`, etc.)! `dev` frequently has `pg_trgm` installed while `prod` lacks it — non-superuser migration roles will fail on `CREATE EXTENSION IF NOT EXISTS pg_trgm;` unless a DBA pre-installs it.
- **Secondary table guard**: If raw/materialized tables exist outside Prisma's base schema, wrap conditional DDL in `DO $$ BEGIN IF to_regclass('public.tbl') IS NOT NULL THEN ... END IF; END $$;`.

## 4. `OFFSET` Pagination & Rebuttal Evidence
- Before rewriting every paginated endpoint to cursor-only (breaking numbered UI tables), measure actual table cardinality and run `EXPLAIN (ANALYZE, BUFFERS)` on `prod`:
  - Example: On a ~5,000-row table (`~1,100` active), `LIMIT 20 OFFSET 780` may take ~9 ms (`COUNT(*)` ~1.4 ms) — safe when capped (`perPage <= 100`), whereas keyset takes ~1.5 ms.
  - **Best-practice hybrid**: Enforce strict `@Max` DTO caps on `page`/`perPage`, cache `COUNT(*)` in Redis (`60s` keyed by filter hash), and expose **opt-in keyset `cursor`** pagination (`LIMIT take + 1`, skipping `COUNT(*)` and `OFFSET`) for crawlers and infinite scroll.

## 5. In-Memory `Map` Caches vs Redis L2 & Infinite TTL Rebuttal
- **Problems with `new Map()` alone**:
  1. Zero sharing across multiple app pods/replicas (`N` replicas = `N×` cold misses).
  2. Calling `cache.clear()` when `size >= MAX_ENTRIES` causes a sudden latency spike (cache cliff).
- **Upgrade architecture**:
  - **L1**: Bounded per-process `Map` with single-entry oldest/LRU eviction + **in-flight promise deduplication** (`Map<string, Promise<T>>`).
  - **L2**: Shared Redis JSON/Set cache with circuit-breaker fail-open when Redis is unavailable.
  - **Bulk snapshot when bounded**: If an existence check queries a finite catalog (e.g., 3,000 stock tickers), hydrate 1 Redis key (`symbols:known`, 24h TTL) + 5m L1 `Set` instead of thousands of per-item upstream checks.
  - **Why Infinite TTL (`no TTL`) is unsafe**: Newly listed entities would stick permanently in negative cache (`404`), delisted entities would fail to expire, and transient upstream 5xx errors could poison cache forever. Use tiered TTLs (e.g., `24h` found, `1h` confirmed `404`, `30s` transient error).

## 6. PostgreSQL `pg_settings` & Telemetry Log Bloat Sanity Check
Inspect Query #3 (largest tables) and Query #8 (`pg_settings`) in [`scripts/pg_audit.sql`](../scripts/pg_audit.sql) alongside schema/index findings:
- **Stock Defaults Under-Utilizing Server & SSD/NVMe IOPS**:
  - `shared_buffers = 128MB` (stock default): leaves hot tables/indexes competing with OS page cache; typically size to ~25% of DB RAM (within container `shm_size` and cgroup limits).
  - `work_mem = 4MB` (stock default): causes non-trivial sorts and hash joins to spill to temporary disk (`Sort Method: external merge Disk` in `EXPLAIN (ANALYZE, BUFFERS)`).
  - `random_page_cost = 4` (spinning-HDD default): on SSD/NVMe storage, biases the query planner toward `Seq Scan` instead of `Index Scan`; lower to `1.1–1.5` alongside `effective_cache_size` (~50–75% of RAM).
- **Oversized `work_mem * max_connections` RAM Spike / OOM Risk**:
  - `work_mem` is allocated **per sort/hash node per query**, not once per connection. High `work_mem` paired with high `max_connections` (`200+` without connection pooling) creates a multi-GB peak memory envelope (`max_connections × work_mem × concurrent_ops`) that risks Linux OOM kills under traffic bursts. Keep `work_mem` moderate (`8MB–32MB`), place PgBouncer / bounded app pools in front of Postgres, and use `SET LOCAL work_mem` only inside isolated analytics queries.
- **Un-Pruned CMS / Telemetry Audit Log Bloat (`>= 20%` of DB Size)**:
  - Check Query #3 (`pg_stat_user_tables` ordered by `pg_total_relation_size`): unbounded audit/request/webhook tables (e.g., `strapi_audit_logs`, `audit_logs`, job history, event logs) frequently swell to **20%+ of total database storage**, inflating backup/restore windows, slowing `VACUUM`, and thrashing shared buffers.
  - Enforce scheduled batched retention pruning (or monthly range partitions + `DROP TABLE` on expired partitions) and ship long-term audit telemetry to object storage or an observability backend rather than primary OLTP Postgres.
