-- ============================================================================
-- op-audit Read-Only PostgreSQL Diagnostic Suite (SELECT Only)
-- Safe to run against production replicas or via read-only Postgres MCP.
-- ============================================================================

-- 1. Stats Window & Buffer Cache Hit Ratio
SELECT
  datname,
  stats_reset,
  pg_size_pretty(pg_database_size(datname)) AS db_size,
  ROUND(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2) AS buffer_hit_pct
FROM pg_stat_database
WHERE datname = current_database();

-- 2. Installed Extensions (verify pg_trgm / pgcrypto across BOTH dev and prod!)
SELECT extname, extversion
FROM pg_extension
ORDER BY extname;

-- 3. Largest Tables, Live/Dead Tuples & Sequential Scan Hotspots
SELECT
  schemaname,
  relname AS table_name,
  pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
  n_live_tup,
  n_dead_tup,
  seq_scan,
  idx_scan,
  ROUND(100.0 * idx_scan / NULLIF(seq_scan + idx_scan, 0), 2) AS idx_scan_pct
FROM pg_stat_user_tables
ORDER BY pg_total_relation_size(relid) DESC
LIMIT 30;

-- 4. Full Index Inventory with Exact Definition & Constraint Ownership
SELECT
  n.nspname AS schemaname,
  c.relname AS table_name,
  i.relname AS index_name,
  s.idx_scan,
  s.idx_tup_read,
  pg_size_pretty(pg_relation_size(i.oid)) AS index_size,
  pg_relation_size(i.oid) AS size_bytes,
  ix.indisunique,
  ix.indisprimary,
  EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.oid) AS is_constraint,
  pg_get_indexdef(i.oid) AS indexdef
FROM pg_stat_user_indexes s
JOIN pg_class i ON i.oid = s.indexrelid
JOIN pg_class c ON c.oid = s.relid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_index ix ON ix.indexrelid = i.oid
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY n.nspname, c.relname, s.idx_scan ASC, i.relname;

-- 5. Exact Duplicate Non-Constraint Indexes (same table, keys, classes, options, exprs, predicate)
SELECT
  n.nspname AS schemaname,
  c.relname AS table_name,
  array_agg(i.relname ORDER BY i.relname) AS duplicate_indexes,
  pg_get_indexdef(MIN(i.oid)) AS sample_def
FROM pg_index ix
JOIN pg_class i ON i.oid = ix.indexrelid
JOIN pg_class c ON c.oid = ix.indrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND ix.indisvalid
GROUP BY
  n.nspname, c.relname, ix.indrelid, ix.indkey, ix.indclass,
  ix.indoption, pg_get_expr(ix.indexprs, ix.indrelid),
  pg_get_expr(ix.indpred, ix.indrelid)
HAVING COUNT(*) > 1;

-- 6. Unused Non-Unique, Non-Constraint Indexes (Verify stats_reset before dropping!)
SELECT
  n.nspname AS schemaname,
  c.relname AS table_name,
  i.relname AS index_name,
  pg_size_pretty(pg_relation_size(i.oid)) AS wasted_size,
  pg_relation_size(i.oid) AS size_bytes,
  pg_get_indexdef(i.oid) AS indexdef
FROM pg_stat_user_indexes s
JOIN pg_class i ON i.oid = s.indexrelid
JOIN pg_class c ON c.oid = s.relid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_index ix ON ix.indexrelid = i.oid
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND s.idx_scan = 0
  AND NOT ix.indisunique
  AND NOT ix.indisprimary
  AND NOT EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.oid)
ORDER BY pg_relation_size(i.oid) DESC;

-- 7. Foreign Keys Missing a Supporting Leading Index
SELECT
  n.nspname AS schemaname,
  c.relname AS table_name,
  con.conname AS fk_name,
  pg_get_constraintdef(con.oid) AS fk_def
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE con.contype = 'f'
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND NOT EXISTS (
    SELECT 1
    FROM pg_index ix
    WHERE ix.indrelid = con.conrelid
      AND ix.indisvalid
      AND (string_to_array(ix.indkey::text, ' ')::int2[])[1:array_length(con.conkey, 1)] = con.conkey
  )
ORDER BY n.nspname, c.relname, con.conname;

-- 8. Key Memory & Planner Settings (detect untuned defaults or OOM work_mem * max_connections risks)
SELECT
  name,
  setting,
  unit,
  current_setting(name) AS formatted_value,
  boot_val,
  source
FROM pg_settings
WHERE name IN (
  'shared_buffers',
  'work_mem',
  'maintenance_work_mem',
  'effective_cache_size',
  'random_page_cost',
  'effective_io_concurrency',
  'max_connections'
)
ORDER BY name;
