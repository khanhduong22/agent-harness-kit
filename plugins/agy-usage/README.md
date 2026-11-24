# agy-usage — Antigravity Token, Cost & Multi-Account Quota Control Plane

A zero-dependency native Antigravity MCP App plugin and standalone localhost control plane for multi-account AI quota management, per-project USD/VND cost analytics, 5-hour rolling sprint tracking, and all-time historical collection across Antigravity, Claude Code, and Codex.

## Features

- **Surfaces**: Global left sidebar (`Usage & Quota`), right auxiliary pane (`+` menu), inline conversation cards, `/agy-usage` skill, and standalone `--web` browser UI.
- **Multi-Account Pool & Quotas (`Pool & Quotas` tab)**:
  - Three provider swimlanes (**Google Gemini Cloud**, **Anthropic Claude Suite**, **OpenAI Chat GPT Suite**) with `VI / EN` toggle and 4 live KPI cards.
  - Supports 5 account kinds: `antigravity_live` (5h/weekly SVG ring gauges via `live_quotas.json`), `cli_profile` (isolated `CLAUDE_CONFIG_DIR` / `CODEX_HOME` / `CLOUDSDK_CONFIG`), `newapi_proxy`, `openrouter`, and `direct_api` (SSRF-validated HTTPS/loopback endpoints).
  - Secure credential storage in macOS Keychain (`agy-usage-pool`) with automatic `0600` `${PLUGIN_DATA}/secrets.json` fallback; pinning writes `0600` `~/.agent-accounts/active.env`.
  - Live Antigravity model quota sync via the `sync_antigravity_quotas` MCP tool (`visibility: ["model", "app"]`).
- **Project Spend & All-Time Analytics (`Project Spend` tab)**:
  - Pure Antigravity default + one-click `+ Claude & Codex` toggle across `7D / Week`, `Today`, `30D`, and `All` (switching chart to `All-Time Monthly Burn`).
  - Recovers Antigravity `Model Selection` steps missing `"model"`, non-double-counting Claude `stats-cache.json` + `~/.claude.json` archive deltas, and Codex `archived_sessions` + read-only `state_5.sqlite` threads.
  - Preloaded 2026 pricing tiers (Gemini Pro standard/`>200k`, Flash/Lite, Claude Opus/Sonnet/Haiku with 5m/1h cache write, OpenAI/Codex, GLM-5) with editable overrides and USD/VND FX rate.
- **Localhost Proxy Gateway (`--web`)**:
  - Loopback-locked HTTP server (`127.0.0.1` Host & CSRF `Origin` checks) serving the UI, `/api/rpc`, and an OpenAI/Anthropic-compatible `/v1/*` proxy supporting `global_sticky` and `priority_failover` (auto-cooldown `300s` on HTTP `429`/`402`).

## CLI & Standalone Usage

```bash
# Snapshot CLI
python3 plugins/agy-usage/server/main.py --cli --period week
python3 plugins/agy-usage/server/main.py --cli --period all --all-harnesses --json

# Standalone Web Control Plane & /v1/* Local Proxy Gateway (default port 8787)
python3 plugins/agy-usage/server/main.py --web --port 8787

# Standalone All-Time Collector CLI (JSON + CSV export + clean cache rebuild)
plugins/agy-usage/bin/collect-all-time --rebuild
plugins/agy-usage/bin/collect-all-time --json --export /tmp/all-time.json --csv /tmp/all-time.csv
```
