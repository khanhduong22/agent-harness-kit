---
name: agy-usage
description: "Use when inspecting Antigravity token consumption, estimating per-project USD/VND costs, checking 5-hour rolling sprint spend, syncing live Antigravity model quotas, managing multi-account AI quota pools, or tracking weekly quota limits. Triggers on '/agy-usage', 'token usage', 'weekly quota', 'quota tuần', 'project cost', 'account pool', or 'how many tokens'."
---

# Usage & Quota Analytics & Multi-Account Control Plane (`agy-usage`)

Interactive Antigravity MCP App plugin and standalone localhost control plane for multi-account quota monitoring (Gemini, Claude, OpenAI), per-project token/USD/VND accounting, 5-hour sprint tracking, and all-time historical recovery.

## Preferred Workflow

1. **Interactive Dashboard (Primary)**:
   - Call `open_usage_dashboard` on the `agy-usage_dashboard` MCP server to render the interactive UI (`Pool & Quotas` view + `Project Spend` view) inline or in the side pane.
   - Supported optional arguments:
     - `period`: `"week"` (default), `"today"`, `"30d"`, `"all"` (renders `All-Time Monthly Burn` chart)
     - `include_external_harnesses`: `false` (default, pure Antigravity) or `true` (adds Claude Code + Codex logs)
     - `project`: optional normalized project slug filter

2. **Sync Live Antigravity Quotas (`sync_antigravity_quotas`)**:
   - When the user asks to refresh or display exact live Antigravity IDE model percentages/resets, call `sync_antigravity_quotas` with `{ "models": [...], "display_names": {...}, "quotas": { model_id: { "quota_remaining": "95%", "quota_resets": "2026-11-24T02:39:56Z" } } }`.
   - Persists `${PLUGIN_DATA}/live_quotas.json` atomically and immediately refreshes `antigravity_live` account gauges in the Pool & Quotas dashboard.

3. **Project Focus Lookup**:
   - Call `query_project_usage` with `{ "project": "<repo-or-slug>", "period": "week" }` when the user asks about a single repository or workspace.

4. **Multi-Account Pool & Active Profile Switching**:
   - Manage accounts across `antigravity_live`, `cli_profile`, `newapi_proxy`, `openrouter`, and `direct_api` kinds inside the `Pool & Quotas` tab.
   - Secrets are stored in macOS Keychain (`agy-usage-pool`) with automatic fallback to `chmod 0600` `${PLUGIN_DATA}/secrets.json` (never exposed in snapshots or JSON-RPC payloads).
   - Pinning an account writes `chmod 0600` `~/.agent-accounts/active.env` (`AGY_ACTIVE_ACCOUNT` plus provider-specific `CLAUDE_CONFIG_DIR`/`ANTHROPIC_*`, `CODEX_HOME`/`OPENAI_*`, `CLOUDSDK_CONFIG`/`GEMINI_*` exports) and supports `global_sticky` or `priority_failover` routing.

5. **Standalone Web UI & Local Proxy Gateway (`--web`)**:
   - Launch the localhost-locked web dashboard, `/api/rpc` control plane, and OpenAI/Anthropic-compatible `/v1/*` proxy gateway (with automatic `429`/`402` 5-minute cooldown failover in `priority_failover` mode):
     ```bash
     python3 ~/.gemini/config/plugins/agy-usage/server/main.py --web --port 8787
     ```

6. **CLI Snapshot & All-Time Historical Collector (`bin/collect-all-time`)**:
   - Quick snapshot diagnostic:
     ```bash
     python3 ~/.gemini/config/plugins/agy-usage/server/main.py --cli --period week --all-harnesses
     ```
   - Full all-time report (`all_time_report.json`, terminal summary, `--json`, `--export`, `--csv`, `--rebuild`, `--antigravity-only`):
     ```bash
     ~/.gemini/config/plugins/agy-usage/bin/collect-all-time --rebuild
     ```

## Attribution & Accounting Notes

- Antigravity `transcript.jsonl` tracks `Model Selection` changes to recover historical steps missing explicit `"model"` keys without skipping tokens.
- Claude Code reconciliation (`scan_claude_archives`) compares `~/.claude/projects/**/*.jsonl` against `~/.claude.json` (`lastModelUsage`) and `~/.claude/stats-cache.json` (`modelUsage` + `dailyModelTokens`) and adds only positive deltas so pruned history is recovered with zero double-counting.
- Codex scanning merges `~/.codex/sessions/**/*.jsonl`, `~/.codex/archived_sessions/**/*.jsonl`, and read-only `~/.codex/state_5.sqlite` (`threads` metadata + missing-rollout legacy token recovery).
- Subagents and worktrees (`~/.agent-worktrees/<repo>/*`) roll up to normalized Git roots; multi-repo workspaces split `1/N`.
- SQLite reads against `conversation_summaries.db` and `state_5.sqlite` strictly use read-only URI mode (`?mode=ro` / `?immutable=1`).
